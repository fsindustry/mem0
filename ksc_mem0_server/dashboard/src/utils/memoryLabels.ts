/** 记忆类型/策略类型术语映射(前端统一展示中文)。 */

// 策略类型/记忆类型 → 中文
const TYPE_LABELS: Record<string, string> = {
  fact: "事实记忆",
  profile: "用户画像",
  summary: "会话摘要",
  global: "全局策略",
};

/** 把后端原始类型(fact/profile/summary)转为中文展示;未知值原样返回。 */
export function typeLabel(t?: string): string {
  if (!t) return "-";
  return TYPE_LABELS[t] ?? t;
}

/** 记忆类型下拉选项(新增记忆弹窗用)。 */
export const MEMORY_TYPE_OPTIONS = [
  { label: "事实记忆", value: "fact" },
  { label: "用户画像", value: "profile" },
  { label: "会话摘要", value: "summary" },
];
