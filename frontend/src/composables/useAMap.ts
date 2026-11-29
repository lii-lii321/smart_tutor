import { ref, shallowRef, onBeforeUnmount, type Ref } from "vue";
import {
  loadAMap,
  initMap,
  createOrderMarker,
  buildOrderPinIcon,
  locateCurrentPosition,
  type AMapNamespace,
  type OrderPinIcon,
} from "@/utils/amap";
import type { PublicOrderBrief } from "@/api/types";
import { showToast } from "vant";

/**
 * 订单坐标有效性：中国境内粗框 + 排除 (0,0) 兜底值。
 * 导入链路已卡经纬度范围，但历史数据/地理编码失败仍可能产生无效点——
 * 这类单不上图钉（拖飞视野/掉海里），列表标「位置待定」。lite 与老版共用口径。
 */
export function isValidCoord(lng: number, lat: number): boolean {
  if (!Number.isFinite(lng) || !Number.isFinite(lat)) return false;
  if (lng === 0 && lat === 0) return false;
  return lng >= 73 && lng <= 136 && lat >= 3 && lat <= 54;
}

/** LabelsLayer 路径的轻量类型（JSAPI 2.0 自带，官方类型包未覆盖） */
interface AMapLabelMarker {
  on(event: string, handler: () => void): void;
  setIcon(icon: { image: string; size: [number, number]; anchor: string }): void;
}
interface AMapLabelsLayer {
  add(pin: AMapLabelMarker | AMapLabelMarker[]): void;
  remove(pin: AMapLabelMarker | AMapLabelMarker[]): void;
}

interface PinMeta {
  lng: number;
  lat: number;
  label: string;
  iconNormal: OrderPinIcon;
  iconActive: OrderPinIcon;
}

/**
 * 橱窗地图生命周期与标记管理（自 Board.vue 拆出，P1-1）：
 * 初始化/销毁、订单标记渲染与高亮、当前定位。
 * 城市上下文/地理编码属于业务层，留在视图（通过 getMap 操作地图实例）。
 *
 * 渲染路径：SDK 带 LabelsLayer 时走 canvas 批量渲染（单层画布承载几千图钉，
 * 200+ 单 DOM 逐枚挂载在低端手机上仍掉帧），缺失时回退 DOM Marker 逐枚路径。
 * 两路共用差量 diff：按 id+坐标+文案快照比对，未变更的复用，只增删/重建变化项。
 */
export function useAMap(options: {
  mapRef: Ref<HTMLDivElement | undefined>;
  containerId: string;
  /** 点击订单标记时回调（打开订单操作面板） */
  onMarkerClick: (order: PublicOrderBrief) => void;
  /** 无价单图钉文案（老 Board 默认"自带价"；lite 传"待定价"——成因是解析未定价，非教员报价模式） */
  unpricedLabel?: string;
}) {
  const locating = ref(false);
  // shallowRef：地图实例无需深层代理，且 AMap 对象不适合被 Vue 代理
  const mapInstance = shallowRef<AMap.Map | null>(null);
  let disposed = false;
  /** 并发渲染守卫：renderMarkers 异步加载 SDK 期间若又被触发，旧一轮作废 */
  let renderToken = 0;

  // canvas 批量路径（LabelsLayer）
  let pinLayer: AMapLabelsLayer | null = null;
  const pinByOrderId = new Map<number, AMapLabelMarker>();
  const pinMetaByOrderId = new Map<number, PinMeta>();
  let highlightedPin: AMapLabelMarker | null = null;
  let highlightedPinId: number | null = null;

  // DOM 逐枚路径（LabelsLayer 不可用时的回退）
  const markerByOrderId = new Map<number, AMap.Marker>();
  const markerMetaByOrderId = new Map<number, { lng: number; lat: number; label: string }>();
  let highlightedMarker: AMap.Marker | null = null;

  /** 确保地图已初始化并返回 AMap 命名空间；卸载后调用会抛错。 */
  async function ensureMap(): Promise<AMapNamespace> {
    const AMap = await loadAMap();
    if (disposed) {
      throw new Error("map disposed");
    }
    if (!mapInstance.value) {
      mapInstance.value = initMap(AMap, options.containerId);
    }
    return AMap;
  }

  function getMap(): AMap.Map | null {
    return mapInstance.value;
  }

  function isReady(): boolean {
    return !!mapInstance.value;
  }

  function isDisposed(): boolean {
    return disposed;
  }

  async function renderMarkers(orders: PublicOrderBrief[], fitView = true) {
    const map = mapInstance.value;
    if (!map) return;
    const token = ++renderToken;
    const AMap = await loadAMap();
    // SDK 加载/await 期间可能又有新一轮渲染触发：过期令牌直接作废，
    // 防止两轮交错留下半套标记
    if (token !== renderToken || disposed) return;

    const amapExt = AMap as unknown as {
      LabelsLayer?: new (opts: Record<string, unknown>) => AMapLabelsLayer;
      LabelMarker?: new (opts: Record<string, unknown>) => AMapLabelMarker;
    };
    if (amapExt.LabelsLayer && amapExt.LabelMarker) {
      const LabelsLayer = amapExt.LabelsLayer;
      const LabelMarker = amapExt.LabelMarker;
      renderPinsLayer(map, AMap, { LabelsLayer, LabelMarker }, orders, fitView);
    } else {
      await renderDomMarkers(map, AMap, orders, fitView);
    }
  }

  function labelOf(order: PublicOrderBrief): string {
    const unpricedLabel = options.unpricedLabel ?? "自带价";
    // 单位恒为"次"：base_price 语义是"单次课酬"（导入时已按每小时价×课时长度折算），
    // 按 price_total 含"小时//h"切换会把 60/h×2h=120 的单次价错标成 ¥120/小时
    return order.needs_manual_price ? unpricedLabel : `¥${order.base_price}/次`;
  }

  /** canvas 批量路径：单层 LabelsLayer 承载全部图钉，差量增删。 */
  function renderPinsLayer(
    map: AMap.Map,
    AMap: AMapNamespace,
    amapExt: { LabelsLayer: new (opts: Record<string, unknown>) => AMapLabelsLayer; LabelMarker: new (opts: Record<string, unknown>) => AMapLabelMarker },
    orders: PublicOrderBrief[],
    fitView: boolean
  ): void {
    if (!pinLayer) {
      pinLayer = new amapExt.LabelsLayer({ collision: false, animation: false });
      map.add(pinLayer as unknown as AMap.Marker);
    }

    const nextByOrderId = new Map<number, PublicOrderBrief>();
    for (const order of orders) nextByOrderId.set(order.id, order);

    // 消失/变更（坐标或文案）的移除，未变更的复用
    for (const [orderId, pin] of pinByOrderId) {
      const next = nextByOrderId.get(orderId);
      const meta = pinMetaByOrderId.get(orderId);
      const unchanged =
        next &&
        meta &&
        meta.label === labelOf(next) &&
        meta.lng === Number(next.lng) &&
        meta.lat === Number(next.lat);
      if (unchanged) continue;
      pinLayer!.remove(pin);
      pinByOrderId.delete(orderId);
      pinMetaByOrderId.delete(orderId);
      if (highlightedPin === pin) {
        highlightedPin = null;
        highlightedPinId = null;
      }
    }

    for (const order of orders) {
      if (pinByOrderId.has(order.id)) continue;
      const label = labelOf(order);
      const meta: PinMeta = {
        lng: Number(order.lng),
        lat: Number(order.lat),
        label,
        iconNormal: buildOrderPinIcon(label, false),
        iconActive: buildOrderPinIcon(label, true),
      };
      const pin = new amapExt.LabelMarker({
        position: [order.lng, order.lat],
        icon: { image: meta.iconNormal.image, size: meta.iconNormal.size, anchor: "bottom-center" },
        zIndex: 100,
      });
      pin.on("click", () => options.onMarkerClick(order));
      pinLayer!.add(pin);
      pinByOrderId.set(order.id, pin);
      pinMetaByOrderId.set(order.id, meta);
    }

    // 自动适配视野：LabelMarker 不被 setFitView 收录，按订单点集自算边界加 8% 余量
    if (fitView && orders.length > 0) {
      let minLng = Infinity;
      let minLat = Infinity;
      let maxLng = -Infinity;
      let maxLat = -Infinity;
      for (const order of orders) {
        const lng = Number(order.lng);
        const lat = Number(order.lat);
        if (!Number.isFinite(lng) || !Number.isFinite(lat)) continue;
        minLng = Math.min(minLng, lng);
        maxLng = Math.max(maxLng, lng);
        minLat = Math.min(minLat, lat);
        maxLat = Math.max(maxLat, lat);
      }
      if (Number.isFinite(minLng)) {
        const padLng = Math.max(0.02, (maxLng - minLng) * 0.08);
        const padLat = Math.max(0.02, (maxLat - minLat) * 0.08);
        const BoundsCtor = (AMap as unknown as {
          Bounds: new (sw: [number, number], ne: [number, number]) => AMap.Bounds;
        }).Bounds;
        map.setBounds(new BoundsCtor([minLng - padLng, minLat - padLat], [maxLng + padLng, maxLat + padLat]));
      }
    }
  }

  /** DOM 逐枚回退路径（LabelsLayer 缺失的旧 SDK）。 */
  async function renderDomMarkers(
    map: AMap.Map,
    AMap: AMapNamespace,
    orders: PublicOrderBrief[],
    fitView: boolean
  ): Promise<void> {
    const nextByOrderId = new Map<number, PublicOrderBrief>();
    for (const order of orders) nextByOrderId.set(order.id, order);

    for (const [orderId, marker] of markerByOrderId) {
      const next = nextByOrderId.get(orderId);
      const meta = markerMetaByOrderId.get(orderId);
      const unchanged =
        next &&
        meta &&
        meta.label === labelOf(next) &&
        meta.lng === Number(next.lng) &&
        meta.lat === Number(next.lat);
      if (unchanged) continue;
      map.remove(marker);
      markerByOrderId.delete(orderId);
      markerMetaByOrderId.delete(orderId);
      if (highlightedMarker === marker) highlightedMarker = null;
    }

    const nextMarkers: AMap.Marker[] = [];
    for (const order of orders) {
      let marker = markerByOrderId.get(order.id);
      if (!marker) {
        const label = labelOf(order);
        marker = createOrderMarker(AMap, order.lng, order.lat, label, () =>
          options.onMarkerClick(order)
        );
        map.add(marker);
        markerByOrderId.set(order.id, marker);
        markerMetaByOrderId.set(order.id, {
          lng: Number(order.lng),
          lat: Number(order.lat),
          label,
        });
      }
      nextMarkers.push(marker);
    }

    // 自动适配视野
    if (fitView && nextMarkers.length > 0) {
      map.setFitView(nextMarkers);
    }
  }

  /** 高亮/取消高亮都要动 Marker 的 DOM 内容：getContent 可能是字符串，先收窄 */
  function setMarkerActive(marker: AMap.Marker, active: boolean) {
    const content = marker.getContent();
    if (content instanceof HTMLElement) {
      content.classList.toggle("order-marker--active", active);
    }
  }

  /** canvas 路径：恢复上一枚高亮图钉为普通态。 */
  function restorePinHighlight() {
    if (!highlightedPin || highlightedPinId === null) return;
    const meta = pinMetaByOrderId.get(highlightedPinId);
    if (meta) {
      highlightedPin.setIcon({
        image: meta.iconNormal.image,
        size: meta.iconNormal.size,
        anchor: "bottom-center",
      });
    }
    highlightedPin = null;
    highlightedPinId = null;
  }

  /** 推荐卡点击/详情「在地图上查看」：放大到楼栋级并高亮目标标记。 */
  function focusOrder(order: Pick<PublicOrderBrief, "id" | "lng" | "lat">): boolean {
    const lng = Number(order.lng);
    const lat = Number(order.lat);
    if (!mapInstance.value || !Number.isFinite(lng) || !Number.isFinite(lat)) {
      return false;
    }
    mapInstance.value.setZoomAndCenter(16, [lng, lat]);

    const pin = pinByOrderId.get(order.id);
    if (pin) {
      if (highlightedPin && highlightedPin !== pin) restorePinHighlight();
      const meta = pinMetaByOrderId.get(order.id);
      if (meta) {
        pin.setIcon({
          image: meta.iconActive.image,
          size: meta.iconActive.size,
          anchor: "bottom-center",
        });
        highlightedPin = pin;
        highlightedPinId = order.id;
      }
      return true;
    }

    const marker = markerByOrderId.get(order.id);
    if (marker) {
      if (highlightedMarker) {
        try {
          highlightedMarker.setzIndex(100);
        } catch {
          /* 旧版本 API 兼容 */
        }
        setMarkerActive(highlightedMarker, false);
      }
      try {
        marker.setzIndex(300);
      } catch {
        /* 同上 */
      }
      setMarkerActive(marker, true);
      highlightedMarker = marker;
    }
    return true;
  }

  async function locateUser() {
    if (!mapInstance.value || locating.value) return;
    locating.value = true;
    try {
      const AMap = await loadAMap();
      const [lng, lat] = await locateCurrentPosition(AMap);
      mapInstance.value.setZoomAndCenter(15, [lng, lat]);
      showToast("已定位到当前位置");
    } catch {
      // 浏览器只在 HTTPS（或 localhost）开放定位 API：HTTP 访问时连权限弹窗都不会出现，
      // 提示语按真实原因区分，避免引导用户去找不存在的权限开关
      if (window.isSecureContext === false) {
        showToast("定位需 HTTPS 环境，正式部署后可用；可按城市手动找单");
      } else {
        showToast("定位失败，请检查浏览器定位权限或稍后再试");
      }
    } finally {
      locating.value = false;
    }
  }

  /** 卸载时必须销毁地图：否则每次进板都泄漏一份 AMap.Map + marker 及其闭包 */
  function destroy() {
    disposed = true;
    const map = mapInstance.value;
    if (map && typeof map.destroy === "function") {
      try {
        map.destroy();
      } catch {
        /* 旧版本 SDK destroy 缺失时忽略 */
      }
    }
    mapInstance.value = null;
    pinLayer = null;
    pinByOrderId.clear();
    pinMetaByOrderId.clear();
    highlightedPin = null;
    highlightedPinId = null;
    markerByOrderId.clear();
    markerMetaByOrderId.clear();
    highlightedMarker = null;
  }

  onBeforeUnmount(destroy);

  return {
    locating,
    ensureMap,
    getMap,
    isReady,
    isDisposed,
    renderMarkers,
    focusOrder,
    locateUser,
    destroy,
  };
}
