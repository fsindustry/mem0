import { Select, DatePicker, Space } from "antd";
import type { Dayjs } from "dayjs";

const { RangePicker } = DatePicker;

export interface TimeRangeValue {
  range?: string;
  start?: string;
  end?: string;
  bucket?: string;
}

interface Props {
  value: TimeRangeValue;
  onChange: (v: TimeRangeValue) => void;
  /** 是否显示 bucket 选择(token_metrics trend 用) */
  showBucket?: boolean;
}

const RANGE_OPTIONS = [
  { label: "近 1 小时", value: "1h" },
  { label: "今天", value: "today" },
  { label: "昨天", value: "yesterday" },
  { label: "近 24 小时", value: "24h" },
  { label: "近 7 天", value: "7d" },
  { label: "近 30 天", value: "30d" },
];

const BUCKET_OPTIONS = [
  { label: "30 秒", value: "30s" },
  { label: "1 分钟", value: "1m" },
  { label: "1 小时", value: "1h" },
  { label: "1 天", value: "1d" },
];

/** 时间范围选择器:快捷值(1h/today/yesterday/7d/30d/24h)+ RangePicker + bucket。 */
export default function TimeRangePicker({ value, onChange, showBucket }: Props) {
  return (
    <Space wrap>
      <Select
        style={{ width: 140 }}
        placeholder="快捷范围"
        value={value.range}
        allowClear
        options={RANGE_OPTIONS}
        onChange={(v) => onChange({ ...value, range: v, start: undefined, end: undefined })}
      />
      <RangePicker
        showTime
        value={value.start && value.end ? ([(undefined as unknown as Dayjs), (undefined as unknown as Dayjs)]) : undefined}
        onChange={(_vals, dateStrings) => {
          if (dateStrings?.[0] && dateStrings?.[1]) {
            onChange({ ...value, start: dateStrings[0], end: dateStrings[1], range: undefined });
          } else {
            onChange({ ...value, start: undefined, end: undefined });
          }
        }}
      />
      {showBucket && (
        <Select
          style={{ width: 110 }}
          placeholder="桶粒度"
          value={value.bucket}
          allowClear
          options={BUCKET_OPTIONS}
          onChange={(v) => onChange({ ...value, bucket: v })}
        />
      )}
    </Space>
  );
}
