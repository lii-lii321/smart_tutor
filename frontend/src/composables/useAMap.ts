import { ref, shallowRef, onBeforeUnmount, type Ref } from "vue";
import { loadAMap, initMap, createOrderMarker, locateCurrentPosition, type AMapNamespace } from "@/utils/amap";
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

/**
 * 橱窗地图生命周期与标记管理（自 Board.vue 拆出，P1-1）：
 * 初始化/销毁、订单标记渲染与高亮、当前定位。
 * 城市上下文/地理编码属于业务层，留在视图（通过 getMap 操作地图实例）。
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
  const markerByOrderId = new Map<number, AMap.Marker>();
  /** 图钉差异比对的快照：坐标/文案变了才重建，其余复用（200+ 单全量重建曾致筛选卡顿） */
  const markerMetaByOrderId = new Map<number, { lng: number; lat: number; label: string }>();
  let highlightedMarker: AMap.Marker | null = null;
  let disposed = false;
  /** 并发渲染守卫：renderMarkers 异步加载 SDK 期间若又被触发，旧一轮作废 */
  let renderToken = 0;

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

    const unpricedLabel = options.unpricedLabel ?? "自带价";
    const labelOf = (order: PublicOrderBrief) =>
      // 单位恒为"次"：base_price 语义是"单次课酬"（导入时已按每小时价×课时长度折算），
      // 按 price_total 含"小时//h"切换会把 60/h×2h=120 的单次价错标成 ¥120/小时
      order.needs_manual_price ? unpricedLabel : `¥${order.base_price}/次`;

    const nextByOrderId = new Map<number, PublicOrderBrief>();
    for (const order of orders) nextByOrderId.set(order.id, order);

    // 差量更新：消失/变更（坐标或文案）的移除重建，未变更的复用既有 DOM 图钉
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

  /** 推荐卡点击/详情「在地图上查看」：放大到楼栋级并高亮目标标记。 */
  function focusOrder(order: Pick<PublicOrderBrief, "id" | "lng" | "lat">): boolean {
    const lng = Number(order.lng);
    const lat = Number(order.lat);
    if (!mapInstance.value || !Number.isFinite(lng) || !Number.isFinite(lat)) {
      return false;
    }
    mapInstance.value.setZoomAndCenter(16, [lng, lat]);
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
