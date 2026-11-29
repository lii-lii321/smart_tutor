import AMapLoader from "@amap/amap-jsapi-loader";

/** AMap 命名空间的值类型（官方类型包以全局 namespace 声明） */
export type AMapNamespace = typeof AMap;

let AMapInstance: AMapNamespace | null = null;
let mapLoaded = false;

export async function loadAMap(): Promise<AMapNamespace> {
  if (AMapInstance) return AMapInstance;

  // JSAPI 2.0 起瓦片服务强制校验安全密钥：未配置时地图初始化成功但底图灰屏
  //（点标等 canvas 覆盖层仍渲染）。配了 VITE_AMAP_SECURITY_CODE 就在脚本加载前挂上。
  const securityCode = import.meta.env.VITE_AMAP_SECURITY_CODE;
  if (securityCode) {
    (window as unknown as Record<string, unknown>)._AMapSecurityConfig = {
      securityJsCode: securityCode,
    };
  }

  // loader 声明为 Promise<any>，显式断言以保留非空收窄
  AMapInstance = (await AMapLoader.load({
    key: import.meta.env.VITE_AMAP_KEY,
    version: import.meta.env.VITE_AMAP_VERSION || "2.0",
    plugins: [
      "AMap.Geocoder",
      "AMap.DistrictSearch",
      "AMap.Marker",
      "AMap.Polygon",
      "AMap.CircleMarker",
      "AMap.Scale",
      "AMap.Geolocation",
      "AMap.LabelsLayer",
    ],
  })) as AMapNamespace;
  mapLoaded = true;
  return AMapInstance;
}

export function isMapReady() {
  return mapLoaded;
}

/**
 * 订单图钉 DOM 工厂：lite 逐点渲染与老版 Board 共用，
 * 保证两种渲染路径视觉完全一致。
 */
function buildOrderMarkerContent(label: string): HTMLDivElement {
  const content = document.createElement("div");
  content.className = "order-marker";
  content.innerHTML = `
    <div style="
      transform: translate(-50%, -100%);
      display: flex;
      flex-direction: column;
      align-items: center;
      cursor: pointer;
    ">
      <div style="
        background: rgba(26, 54, 93, 0.78);
        color: white;
        padding: 3px 8px;
        border-radius: 12px;
        font-size: 12px;
        font-weight: 600;
        white-space: nowrap;
        box-shadow: 0 1px 5px rgba(26,54,93,0.22);
        border: 1px solid rgba(255,255,255,0.88);
      "></div>
      <div style="
        width: 11px;
        height: 11px;
        margin-top: -1px;
        background: rgba(51,65,85,0.92);
        border: 1px solid white;
        border-radius: 50% 50% 50% 0;
        transform: rotate(-45deg);
        box-shadow: 0 1px 4px rgba(51,65,85,0.3);
      ">
        <span style="
          display: block;
          width: 3px;
          height: 3px;
          margin: 2px;
          border-radius: 999px;
          background: white;
        "></span>
      </div>
    </div>
  `;
  // label 可能包含订单数据派生文本：textContent 注入，杜绝 innerHTML 拼接的存储型 XSS
  const labelEl = content.querySelector<HTMLDivElement>(
    ".order-marker > div > div:first-child"
  );
  if (labelEl) labelEl.textContent = label;
  return content;
}

/**
 * 创建自定义图钉 Marker
 */
export function createOrderMarker(
  AMap: AMapNamespace,
  lng: number,
  lat: number,
  label: string,
  onClick: () => void
): AMap.Marker {
  const content = buildOrderMarkerContent(label);

  const marker = new AMap.Marker({
    position: [lng, lat],
    content: content,
    offset: new AMap.Pixel(0, 0),
    zIndex: 100,
  });

  content.onclick = onClick;
  return marker;
}

// ── canvas 图钉（LabelsLayer 批量渲染路径，200+ 单不再逐枚 DOM）──

/** 图钉图标：image 为 dataURL，anchor 取底部中心（尾巴尖对准坐标）。 */
export interface OrderPinIcon {
  image: string;
  size: [number, number];
  anchor: "bottom-center";
}

const BUBBLE_BG = "rgba(26, 54, 93, 0.78)";
const BUBBLE_BORDER = "rgba(255, 255, 255, 0.88)";
const TAIL_BG = "rgba(51, 65, 85, 0.92)";
const PIN_FONT = "600 12px -apple-system, 'PingFang SC', 'Microsoft YaHei', sans-serif";

const pinIconCache = new Map<string, OrderPinIcon>();
const pinActiveIconCache = new Map<string, OrderPinIcon>();

function traceRoundRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number
): void {
  const radius = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + w - radius, y);
  ctx.arcTo(x + w, y, x + w, y + radius, radius);
  ctx.lineTo(x + w, y + h - radius);
  ctx.arcTo(x + w, y + h, x + w - radius, y + h, radius);
  ctx.lineTo(x + radius, y + h);
  ctx.arcTo(x, y + h, x, y + h - radius, radius);
  ctx.lineTo(x, y + radius);
  ctx.arcTo(x, y, x + radius, y, radius);
  ctx.closePath();
}

/**
 * 价格图钉离屏绘制 → PNG dataURL。视觉对齐 DOM 版（气泡+尾巴+白色圆点），
 * active 变体对应 .order-marker--active（气泡放大 1.15 + 品牌色辉光）。
 * 同 label 只绘制一次并缓存：244 单通常只有几十个不同价格。
 */
export function buildOrderPinIcon(label: string, active = false): OrderPinIcon {
  const cache = active ? pinActiveIconCache : pinIconCache;
  const cached = cache.get(label);
  if (cached) return cached;

  const dpr = Math.min(3, Math.max(2, window.devicePixelRatio || 2));
  const measure = document.createElement("canvas").getContext("2d");
  if (!measure) throw new Error("canvas 2d context unavailable");
  measure.font = PIN_FONT;
  const textW = Math.ceil(measure.measureText(label).width);

  const bubbleScale = active ? 1.15 : 1;
  const bw = Math.ceil((textW + 18) * bubbleScale);
  const bh = Math.ceil(24 * bubbleScale);
  const tail = 11;
  const w = bw;
  const h = bh + tail - 1;
  const cx = w / 2;

  const canvas = document.createElement("canvas");
  canvas.width = Math.ceil(w * dpr);
  canvas.height = Math.ceil(h * dpr);
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("canvas 2d context unavailable");
  ctx.scale(dpr, dpr);

  const glow = active ? "rgba(28, 28, 30, 0.95)" : "transparent";

  // 尾巴：旋转 45° 的方块（先画，气泡盖住上缘），尖端即锚点
  ctx.save();
  ctx.shadowColor = glow;
  ctx.shadowBlur = active ? 6 : 4;
  ctx.shadowOffsetY = active ? 0 : 2;
  ctx.translate(cx, bh + tail / 2 - 1);
  ctx.rotate(Math.PI / 4);
  const side = tail / Math.SQRT2;
  ctx.fillStyle = TAIL_BG;
  ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.rect(-side / 2, -side / 2, side, side);
  ctx.fill();
  ctx.stroke();
  ctx.restore();
  ctx.beginPath();
  ctx.arc(cx, bh + tail / 2 - 1, 1.6, 0, Math.PI * 2);
  ctx.fillStyle = "rgba(255, 255, 255, 0.92)";
  ctx.fill();

  // 气泡：圆角矩形 + 白边 + 价格文本
  ctx.save();
  ctx.shadowColor = active ? glow : "rgba(26, 54, 93, 0.22)";
  ctx.shadowBlur = active ? 6 : 5;
  ctx.shadowOffsetY = 1;
  traceRoundRect(ctx, 0.5, 0.5, bw - 1, bh - 1, Math.min(12 * bubbleScale, bh / 2));
  ctx.fillStyle = BUBBLE_BG;
  ctx.fill();
  ctx.restore();
  ctx.strokeStyle = BUBBLE_BORDER;
  ctx.lineWidth = 1;
  traceRoundRect(ctx, 0.5, 0.5, bw - 1, bh - 1, Math.min(12 * bubbleScale, bh / 2));
  ctx.stroke();

  ctx.font = PIN_FONT;
  ctx.fillStyle = "#ffffff";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(label, cx, bh / 2 + 0.5);

  const icon: OrderPinIcon = {
    image: canvas.toDataURL("image/png"),
    size: [w, h],
    anchor: "bottom-center",
  };
  cache.set(label, icon);
  return icon;
}

/**
 * 初始化地图实例
 */
export function initMap(
  AMap: AMapNamespace,
  containerId: string,
  center: [number, number] = [104.065735, 30.659462],
  zoom = 12
): AMap.Map {
  const map = new AMap.Map(containerId, {
    zoom,
    center,
    viewMode: "2D",
    // 底图样式默认标准彩色（normal 内置于 SDK，无远端样式拉取）；要浅灰 light 等
    // 可用 VITE_AMAP_STYLE 覆盖。2026-10-03 用户拍板回彩色——浅灰底抢不过价格图钉
    // 的"地图感"被否，且 normal 是老 Key 时代用户一直看到的样式（无迁移突兀感）
    mapStyle: import.meta.env.VITE_AMAP_STYLE || "amap://styles/normal",
  });

  // 刻度尺放在推荐面板上方，便于判断订单之间的大致距离。
  // Scale 已在 loader plugins 中预载，直接挂控件即可
  map.addControl(
    new AMap.Scale({
      position: "LB",
      offset: new AMap.Pixel(16, 0),
    })
  );

  return map;
}

/**
 * 定位到当前位置（GCJ02，convert: true）。
 *
 * @param options.noIpLocate 禁用 IP 定位兜底：浏览器定位失败时高德默认退回
 *   城市级 IP 定位——"附近 N 公里"这类精确锚点场景应开启（宁失败不凑数，
 *   失败由调用方走各自的兜底），常驻地选点等粗粒度场景保持默认。
 */
export function locateCurrentPosition(
  AMap: AMapNamespace,
  { noIpLocate = false }: { noIpLocate?: boolean } = {},
): Promise<[number, number]> {
  return new Promise((resolve, reject) => {
    const geolocation = new AMap.Geolocation({
      enableHighAccuracy: true,
      timeout: 10000,
      maximumAge: 0,
      convert: true,
      noIpLocate,
      showButton: false,
      showMarker: false,
      showCircle: false,
      panToLocation: false,
    });
    const timer = window.setTimeout(() => reject(new Error("定位超时")), 12000);
    geolocation.getCurrentPosition((status: string, result: AMap.GeolocationResult) => {
      window.clearTimeout(timer);
      if (status !== "complete") {
        reject(new Error(result?.message || "定位失败"));
        return;
      }
      const position = result?.position;
      const lng = Number(position?.lng ?? position?.getLng?.() ?? position?.[0]);
      const lat = Number(position?.lat ?? position?.getLat?.() ?? position?.[1]);
      if (!Number.isFinite(lng) || !Number.isFinite(lat)) {
        reject(new Error("定位结果无效"));
        return;
      }
      resolve([lng, lat]);
    });
  });
}
