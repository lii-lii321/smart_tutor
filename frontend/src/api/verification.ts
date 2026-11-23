import client from "./client";

export interface VerificationStatus {
  verify_status: "none" | "pending" | "approved" | "rejected";
  reject_reason: string | null;
  has_id_card: boolean;
  has_student_cert: boolean;
  has_handheld: boolean;
  verified_at: string | null;
}

export type VerificationKind = "id_card" | "student_cert" | "handheld";

export const verificationApi = {
  /** 当前认证状态与材料齐全情况 */
  get: () => client.get<VerificationStatus>("/teacher/verification").then((r) => r.data),

  /** 提交/重新提交认证材料（合并语义：未重传槽位传 null，后端保留已存文件） */
  submit: (files: { id_card: File | null; student_cert: File | null; handheld?: File | null }) => {
    const form = new FormData();
    if (files.id_card) form.append("id_card", files.id_card);
    if (files.student_cert) form.append("student_cert", files.student_cert);
    if (files.handheld) form.append("handheld", files.handheld);
    return client
      .post<VerificationStatus>("/teacher/verification", form, {
        headers: { "Content-Type": "multipart/form-data" },
      })
      .then((r) => r.data);
  },

  /** 已上传材料的原图（鉴权读取，走 blob 预览） */
  materialUrl: async (kind: VerificationKind): Promise<string | null> => {
    try {
      const resp = await client.get(`/teacher/verification/materials/${kind}`, {
        responseType: "blob",
      });
      return URL.createObjectURL(resp.data as Blob);
    } catch {
      return null;
    }
  },
};
