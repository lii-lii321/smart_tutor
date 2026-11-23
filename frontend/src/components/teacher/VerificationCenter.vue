<script setup lang="ts">
/**
 * 教员认证中心（公安备案合规：姓名/学校/学历未经核验不得采信与展示）。
 * 状态机：none 未提交 → 上传三张材料 → pending 待人工审核 → approved / rejected（附原因，可重交）。
 * 投递前置：未认证（非 approved）时投递接口被后端拦截，教员在此完成闭环。
 */
import { onMounted, ref } from "vue";
import { showToast } from "vant";
import { getApiErrorMessage } from "@/utils/apiError";
import {
  verificationApi,
  type VerificationKind,
  type VerificationStatus,
} from "@/api/verification";
import AppButton from "@/components/ui/AppButton.vue";

const status = ref<VerificationStatus | null>(null);
const loading = ref(true);
const submitting = ref(false);
const rejectReason = ref("");

const idCardFile = ref<File | null>(null);
const studentCertFile = ref<File | null>(null);
const handheldFile = ref<File | null>(null);

const materialPreviews = ref<Record<string, string>>({});

const STATUS_BADGE: Record<string, { text: string; cls: string }> = {
  none: { text: "未认证", cls: "bg-surface-soft text-muted" },
  pending: { text: "待审核", cls: "bg-warning-soft text-warning-deep" },
  approved: { text: "已认证", cls: "bg-success-soft text-success-deep" },
  rejected: { text: "已驳回", cls: "bg-danger-soft text-danger-deep" },
};

function onFileChange(kind: VerificationKind, file: File | undefined) {
  const target = kind === "id_card" ? idCardFile : kind === "student_cert" ? studentCertFile : handheldFile;
  target.value = file ?? null;
}

function fileOf(kind: VerificationKind): File | null {
  return kind === "id_card" ? idCardFile.value : kind === "student_cert" ? studentCertFile.value : handheldFile.value;
}

async function load() {
  loading.value = true;
  try {
    status.value = await verificationApi.get();
    rejectReason.value = status.value?.reject_reason || "";
    // 已上传材料拉取 blob 预览（教员本人鉴权读取）
    for (const kind of ["id_card", "student_cert", "handheld"] as VerificationKind[]) {
      if ((status.value as VerificationStatus)[`has_${kind}` as const]) {
        const url = await verificationApi.materialUrl(kind);
        if (url) materialPreviews.value[kind] = url;
      }
    }
  } catch (e) {
    showToast(getApiErrorMessage(e, "认证状态加载失败"));
  } finally {
    loading.value = false;
  }
}

async function submit() {
  if (!status.value || submitting.value) return;
  if (!fileOf("id_card") && !status.value.has_id_card) {
    showToast("请上传身份证人像面");
    return;
  }
  if (!fileOf("student_cert") && !status.value.has_student_cert) {
    showToast("请上传学生证或学信网验证报告");
    return;
  }
  submitting.value = true;
  try {
    // 合并语义：未重传的槽位不传 File，后端保留已存材料
    status.value = await verificationApi.submit({
      id_card: fileOf("id_card"),
      student_cert: fileOf("student_cert"),
      handheld: fileOf("handheld"),
    });
    showToast(status.value.verify_status === "pending" ? "已提交，等待人工审核" : "已更新");
    idCardFile.value = studentCertFile.value = handheldFile.value = null;
  } catch (e) {
    showToast(getApiErrorMessage(e, "提交失败：网络异常，请重试"));
  } finally {
    submitting.value = false;
  }
}

onMounted(load);
</script>

<template>
  <section class="st-card st-in mx-4 mt-3 rounded-2xl border border-default bg-white p-4 shadow-sm lg:mx-auto lg:max-w-2xl">
    <div class="flex items-center justify-between">
      <h3 class="text-sm font-bold text-primary">认证中心</h3>
      <span
        v-if="status"
        class="rounded-full px-2 py-0.5 text-[11px] font-semibold"
        :class="STATUS_BADGE[status.verify_status]?.cls"
      >{{ STATUS_BADGE[status.verify_status]?.text || "未认证" }}</span>
    </div>

    <p class="mt-2 text-xs leading-5 text-muted">
      平台要求实名与学历核验：上传身份证人像面 + 学生证（或学信网《学籍在线验证报告》截图），
      人工审核通过后点亮「已认证」，学校与学历信息方可在对接中采信。投递订单需先完成认证。
    </p>

    <p v-if="status?.verify_status === 'rejected' && rejectReason" class="mt-2 rounded-md bg-danger-soft px-2 py-1.5 text-xs text-danger-deep">
      驳回原因：{{ rejectReason }}（修改材料后可重新提交）
    </p>
    <p v-if="status?.verify_status === 'approved' && status.verified_at" class="mt-2 text-xs text-success-deep">
      已于 {{ status.verified_at.slice(0, 10) }} 完成认证，感谢配合。
    </p>
    <p v-if="status?.verify_status === 'pending'" class="mt-2 rounded-md bg-warning-soft px-2 py-1.5 text-xs text-warning-deep">
      材料审核中（约 1~2 个工作日），期间暂不可投递订单。
    </p>

    <template v-if="status && status.verify_status !== 'approved'">
      <div class="mt-3 grid grid-cols-1 gap-3">
        <div v-for="kind in (['id_card', 'student_cert', 'handheld'] as const)" :key="kind">
          <div class="mb-1 flex items-center justify-between text-xs">
            <span class="font-medium text-secondary">
              {{ kind === "id_card" ? "身份证人像面（必传）" : kind === "student_cert" ? "学生证 / 学信网验证报告（必传）" : "手持身份证照（选传）" }}
            </span>
            <span v-if="materialPreviews[kind] || fileOf(kind)" class="text-success-deep">已就绪</span>
          </div>
          <van-uploader
            :max-count="1"
            :deletable="true"
            :after-read="(f: any) => onFileChange(kind, f.file)"
            :model-value="fileOf(kind) ? [{ url: materialPreviews[kind], file: fileOf(kind) as File }] : materialPreviews[kind] ? [{ url: materialPreviews[kind] }] : []"
          >
            <van-button size="small" icon="plus" plain>上传图片</van-button>
          </van-uploader>
        </div>
      </div>
      <AppButton class="mt-3" block size="md" :loading="submitting" @click="submit">
        {{ status.verify_status === "rejected" ? "重新提交认证" : status.verify_status === "pending" ? "重新上传并提交" : "提交认证材料" }}
      </AppButton>
    </template>
  </section>
</template>
