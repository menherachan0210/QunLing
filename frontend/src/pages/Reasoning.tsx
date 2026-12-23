import { Check, RefreshCw } from "lucide-react";
import { api, client, errorText, useData } from "../api";
import {
  Badge,
  Button,
  Field,
  Loading,
  Notice,
  SaveBar,
  Section,
  Toggle,
  useAction,
  useDraft,
} from "../ui";

const roles: Record<string, string> = {
  chat: "聊天",
  decision: "参与判断",
  reconcile: "内容复核",
};
const levels: Record<string, string> = {
  provider_default: "跟随服务商",
  disabled: "关闭推理",
  enabled: "启用推理",
  minimal: "最低（minimal）",
  low: "低（low）",
  medium: "中（medium）",
  high: "高（high）",
  xhigh: "更高（xhigh）",
  max: "最高（max）",
};
type Model = {
  name: string;
  roles: string[];
  levels: string[];
  notice: string;
};
const codingPath = "/api/site-reasoning";

export function Reasoning({ active }: { active: boolean }) {
  const remote = useData("/api/runtime", 15000, active),
    draft = useDraft("runtime-reasoning", remote.data?.config),
    coding = useData(codingPath, 15000, active),
    policy = useDraft("site-reasoning", coding.data?.config),
    action = useAction();
  const v = draft.value;
  const settings = policy.value;
  const dirty = draft.dirty || policy.dirty;
  const saved = coding.data?.config;
  const max = settings?.level === "xhigh";
  return (
    <div className="settings-width">
      <Section
        title="推理等级"
        description="保存后对新消息和新任务生效。更高等级可能需要更长时间，消耗更多额度。"
        action={
          <Button
            aria-label="刷新推理设置"
            disabled={action.busy}
            onClick={() => {
              remote.refetch();
              coding.refetch();
            }}
          >
            <RefreshCw size={15} />
            刷新
          </Button>
        }
      >
        <p className="muted">
          共用同一模型的聊天环节一起调整。群网站编程使用独立设置。
        </p>
      </Section>
      <Notice>{remote.error && errorText(remote.error)}</Notice>
      {!v ? (
        <Loading />
      ) : (
        <>
          <fieldset
            className="settings-fieldset"
            disabled={action.busy || !!remote.error}
          >
            {remote.data?.reasoning_models?.map((model: Model) => {
              const role = model.roles[0],
                value = v.reasoning[role];
              const label = model.roles.map((key) => roles[key]).join("、");
              const saved = remote.data.config.reasoning[role];
              return (
                <Section
                  key={model.roles.join()}
                  title={label}
                  description={model.name}
                  action={<Badge>当前：{levels[saved] || saved}</Badge>}
                >
                  <Field label={label + "推理等级"}>
                    <select
                      value={value}
                      onChange={(e) =>
                        draft.setValue({
                          ...v,
                          reasoning: {
                            ...v.reasoning,
                            ...Object.fromEntries(
                              model.roles.map((key) => [key, e.target.value]),
                            ),
                          },
                        })
                      }
                    >
                      {!model.levels.includes(value) && (
                        <option value={value} disabled>
                          {levels[value] || value}（当前保留设置）
                        </option>
                      )}
                      {model.levels.map((level) => (
                        <option key={level} value={level}>
                          {levels[level] || level}
                        </option>
                      ))}
                    </select>
                  </Field>
                  {model.notice && <p className="muted">{model.notice}</p>}
                </Section>
              );
            })}
          </fieldset>
        </>
      )}
      <Notice>{coding.error && errorText(coding.error)}</Notice>
      {settings && saved && (
        <fieldset
          className="settings-fieldset"
          disabled={action.busy || !!coding.error}
        >
          <Section
            title="群网站编程"
            description="适用于这个机器人所有群的 Codex 编程任务。已排队和运行中的任务沿用原设置。"
            action={
              <Badge>
                当前：{levels[saved.level]}
                {saved.auto_escalate && saved.level !== "xhigh"
                  ? " · 自动提升"
                  : ""}
              </Badge>
            }
          >
            <Field label="编程推理等级">
              <select
                value={settings.level}
                onChange={(e) =>
                  policy.setValue({ ...settings, level: e.target.value })
                }
              >
                {["low", "medium", "high", "xhigh"].map((level) => (
                  <option key={level} value={level}>
                    {levels[level]}
                  </option>
                ))}
              </select>
            </Field>
            <Toggle
              label="复杂任务自动提升至 xhigh"
              description={
                max
                  ? "已选最高档，所有编程任务都使用 xhigh。"
                  : "AI 根据需求判断实现难度。全站重构、复杂交互等任务可自动提升，常规修改使用上面选定的等级。"
              }
              checked={!max && settings.auto_escalate}
              disabled={max}
              onChange={(auto_escalate) =>
                policy.setValue({ ...settings, auto_escalate })
              }
            />
            {!coding.data.available && (
              <p className="muted">
                编程服务尚未连接，连接后将使用已保存的设置。
              </p>
            )}
          </Section>
        </fieldset>
      )}
      <SaveBar
        dirty={dirty}
        busy={action.busy}
        conflict={
          draft.conflict ||
          policy.conflict ||
          (draft.dirty && !!remote.error) ||
          (policy.dirty && !!coding.error)
        }
        error={action.error}
        onReset={() => {
          draft.reset();
          policy.reset();
          action.setError("");
        }}
        onSave={() =>
          action.run(
            async () => {
              if (draft.dirty) {
                const data = await api("/api/runtime", v);
                client.setQueryData(["/api/runtime"], data);
                draft.accept(data.config);
              }
              if (policy.dirty) {
                const data = await api(codingPath, settings);
                client.setQueryData([codingPath], data);
                policy.accept(data.config);
              }
            },
            policy.dirty
              ? "推理等级已生效，将用于新任务"
              : "推理等级已生效，将用于新消息",
          )
        }
      />
      {action.success && !dirty && (
        <div className="saved-inline" role="status">
          <Check size={14} />
          {action.success}
        </div>
      )}
    </div>
  );
}
