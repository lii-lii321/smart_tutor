<script setup lang="ts">
import { ref, watch } from "vue";
import AppButton from "@/components/ui/AppButton.vue";
import { copyContact } from "@/utils/clipboard";
import { liteApi, type LiteOrderDetail } from "@/lite/api";

/**
 * 订单详情底部弹层：拉取公开脱敏详情，展示原文/要求/费用三分，
 * 转化动作只有「复制中介微信」——轻薄版不提供投递与家长联系方式。
 */
const props = defineProps<{
  inviteCode: string;
  orderId: number | null;
  fallbackWechat: string | null;
}>();

const emit = defineEmits<{ (e: "show-on-map", order: LiteOrderDetail): void }>();

const visible = defineModel<boolean>("visible", { default: false });

const detail = ref<LiteOrderDetail | null>(null);
const loading = ref(false);
const loadFailed = ref(false);

watch(
  () => [props.orderId, visible.value] as const,
  async ([id, show], [prevId]) => {
    if (!show || id == null) return;
    if (detail.value && prevId === id) return;
    loading.value = true;
    loadFailed.value = false;
    try {
      detail.value = await liteApi.getOrderDetail(props.inviteCode, id);
    } catch {
      loadFailed.value = true;
    } finally {
      loading.value = false;
    }
  },
);

watch(visible, (show) => {
  if (!show) {
    detail.value = null;
    loadFailed.value = false;
  }
});

const wechat = () => detail.value?.contact_wechat || props.fallbackWechat || "";

// 价格单位恒为"次"：base_price 语义是"单次课酬"（导入时已按每小时价×课时长度折算），
// 禁止按 price_total 含"小时"切换——否则 60/h×2h=120 的单次价会错标成 ¥120/小时

function copyWechat() {
  const target = wechat();
  if (!target) return;
  void copyContact(target, "已复制中介微信，添加时说明想看的订单");
}

/**
 * 复制订单信息（主转化动作）：直接复制解析前的微信原文——零损失零折算争议，
 * 中介收到的就是自家群里原文的精确复刻（2026-11-22 用户拍板）。
 * 极老数据无原文时回退结构化字段拼装，保证按钮永远有产出。
 */
function copyOrderInfo() {
  const d = detail.value;
  if (!d) return;
  const raw = String(d.raw_text || "").trim();
  if (!raw) {
    const priceLine = d.needs_manual_price
      ? "待定价"
      : `¥${Number(d.base_price)}/次 · 每周${d.weekly_frequency}次`;
    const lines = [
      `【${d.grade_subject}】${priceLine}`,
      `上课地址：${d.fuzzy_address}`,
      d.requirements ? `学员情况与要求：${d.requirements}` : "",
      `编号：${d.raw_id}`,
      `信息费 ¥${Number(d.calculated_info_fee)}（定金 ¥${Number(d.deposit_amount)} + 尾款 ¥${Number(d.balance_amount)}）`,
    ].filter(Boolean);
    const target = wechat();
    if (target) lines.push(`中介微信：${target}`);
    void copyContact(lines.join("\n"), "该单无原文记录，已复制结构化信息");
    return;
  }
  void copyContact(raw, "已复制订单原文，发给中介即可报单");
}
</script>

<template>
  <van-popup v-model:show="visible" position="bottom" round class="max-h-[80vh]">
    <div class="flex flex-col gap-3 overflow-y-auto px-4 pb-[calc(20px+env(safe-area-inset-bottom))] pt-4">
      <template v-if="loading">
        <van-skeleton title :row="4" />
      </template>

      <template v-else-if="loadFailed || !detail">
        <p class="py-8 text-center text-sm text-secondary">详情加载失败，请稍后重试</p>
      </template>

      <template v-else>
        <div class="flex items-start justify-between gap-2">
          <div class="min-w-0">
            <h3 class="truncate text-base font-semibold text-ink">{{ detail.grade_subject }}</h3>
            <p class="mt-0.5 text-xs text-muted">
              {{ detail.fuzzy_address }}<template v-if="detail.subway_remark"> · {{ detail.subway_remark }}</template>
            </p>
          </div>
          <p class="flex-none text-base font-semibold" :class="detail.needs_manual_price ? 'text-secondary' : 'text-accent'">
            {{ detail.needs_manual_price ? "待定价" : `¥${Number(detail.base_price)}/次` }}
          </p>
        </div>

        <div class="grid grid-cols-3 gap-2 rounded-2xl bg-surface-soft p-3 text-center">
          <div>
            <p class="text-[11px] text-muted">信息费</p>
            <p class="mt-0.5 text-sm font-semibold text-ink">¥{{ Number(detail.calculated_info_fee) }}</p>
          </div>
          <div>
            <p class="text-[11px] text-muted">定金</p>
            <p class="mt-0.5 text-sm font-semibold text-ink">¥{{ Number(detail.deposit_amount) }}</p>
          </div>
          <div>
            <p class="text-[11px] text-muted">尾款</p>
            <p class="mt-0.5 text-sm font-semibold text-ink">¥{{ Number(detail.balance_amount) }}</p>
          </div>
        </div>

        <div class="rounded-2xl border border-default p-3">
          <p class="text-[11px] font-medium text-muted">订单信息</p>
          <p class="mt-1 whitespace-pre-wrap text-xs leading-5 text-secondary">{{ detail.raw_text }}</p>
        </div>

        <div v-if="detail.requirements" class="rounded-2xl border border-default p-3">
          <p class="text-[11px] font-medium text-muted">教员要求</p>
          <p class="mt-1 whitespace-pre-wrap text-xs leading-5 text-secondary">{{ detail.requirements }}</p>
        </div>

        <p class="text-[11px] leading-4 text-muted">
          每周 {{ detail.weekly_frequency }} 次 · 家长联系方式由中介线下对接，感兴趣请直接联系中介微信
        </p>

        <div class="flex gap-3">
          <AppButton
            v-if="Number.isFinite(Number(detail.lng)) && Number.isFinite(Number(detail.lat))"
            variant="secondary"
            block
            @click="emit('show-on-map', detail)"
          >
            <van-icon name="location-o" class="mr-1" /> 在地图上查看
          </AppButton>
          <AppButton v-if="wechat()" variant="secondary" block @click="copyWechat">
            微信号 {{ wechat() }}
          </AppButton>
        </div>
        <AppButton v-if="wechat()" block size="lg" @click="copyOrderInfo">复制订单信息</AppButton>
        <p v-else class="text-center text-xs text-muted">该中介暂未提供联系微信</p>
      </template>
    </div>
  </van-popup>
</template>
