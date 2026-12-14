import { useEffect, useState } from "react";
import {
  ArrowUpRight,
  Check,
  Code2,
  Copy,
  Download,
  Globe2,
  History,
  Laptop,
  RefreshCw,
  Smartphone,
} from "lucide-react";
import { api, errorText, time, useData } from "../api";
import {
  Badge,
  Button,
  Drawer,
  Empty,
  Field,
  Loading,
  Notice,
  PageTitle,
  Section,
  Toggle,
} from "../ui";
import "./sites.css";

type Group = { group_id: string; name: string };
type Version = {
  number: number;
  summary: string;
  author: string;
  updated: number;
  released: number | null;
};
type Site = {
  enabled: boolean;
  revision: number;
  policy: string;
  protected: boolean;
  host: string;
  hosts: string[];
  server_ip?: string;
  domain_status?: string;
  preview_url?: string;
  public_url?: string;
  preview_path?: string;
  public_path?: string;
  live: number;
  draft: number;
  history: Version[];
  used: number;
  limit: number;
  count: number;
  views: number;
  coder: boolean;
};
const size = (value: number) =>
  value >= 1048576
    ? (value / 1048576).toFixed(1) + " MiB"
    : Math.ceil(value / 1024) + " KiB";
const endpoint = "/api/sites";

export function Sites({ active }: { active: boolean }) {
  const groups = useData("/api/proactive/groups", 30000, active);
  const [id, setId] = useState("");
  const items: Group[] = groups.data?.groups || [];
  const group = items.find((g) => g.group_id === id);
  return (
    <>
      <PageTitle
        title="群网站"
        description="选一个群，和群友一起在 QQ 里改网页。"
      >
        <select
          className="site-select"
          aria-label="选择网站所属群"
          value={group?.group_id || ""}
          onChange={(e) => setId(e.target.value)}
        >
          <option value="">选择群聊</option>
          {items.map((g) => (
            <option key={g.group_id} value={g.group_id}>
              {g.name} · {g.group_id}
            </option>
          ))}
        </select>
      </PageTitle>
      {groups.error ? (
        <Notice>{errorText(groups.error)}</Notice>
      ) : groups.isLoading ? (
        <Loading />
      ) : group ? (
        <SitePanel key={group.group_id} group={group} active={active} />
      ) : (
        <div className="site-choose">
          <div>
            <Globe2 size={22} />
            <h2>{items.length ? "选择要管理的网站" : "还没有可用的群"}</h2>
            <p>
              {items.length
                ? "每群独立保存网页、素材和版本。"
                : "请先连接 QQ 并加入群聊。"}
            </p>
          </div>
          <div className="site-group-list">
            {items.map((g) => (
              <button key={g.group_id} onClick={() => setId(g.group_id)}>
                <strong>{g.name}</strong>
                <span>{g.group_id}</span>
                <ArrowUpRight size={16} />
              </button>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

function SitePanel({ group, active }: { group: Group; active: boolean }) {
  const [site, setSite] = useState<Site>(),
    [busy, setBusy] = useState(""),
    [error, setError] = useState(""),
    [note, setNote] = useState("");
  const [enabled, setEnabled] = useState(false),
    [host, setHost] = useState(""),
    [policy, setPolicy] = useState("auto");
  const [locked, setLocked] = useState(false),
    [password, setPassword] = useState("");
  const [mobile, setMobile] = useState(false),
    [live, setLive] = useState(false),
    [copied, setCopied] = useState(false);
  const [source, setSource] = useState<{
      files: Record<string, string>;
      number: number;
    }>(),
    [file, setFile] = useState("index.html");
  const [code, setCode] = useState("");
  const [key, setKey] = useState(0);
  const send = (action: string, fields: Record<string, unknown> = {}) =>
    api(endpoint, {
      group_id: group.group_id,
      revision: site?.revision,
      action,
      ...fields,
    });
  const change = async (
    action: string,
    fields: Record<string, unknown> = {},
    message = "",
  ) => {
    if (busy) return;
    setBusy(action);
    setError("");
    setNote("");
    try {
      const data = await send(action, fields);
      if (action === "export") {
        const bytes = Uint8Array.from(atob(data.zip), (v) => v.charCodeAt(0));
        const link = document.createElement("a");
        link.href = URL.createObjectURL(
          new Blob([bytes], { type: "application/zip" }),
        );
        link.download =
          "site-" + group.group_id + "-v" + fields.number + ".zip";
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
        return;
      }
      if (action === "source") {
        setSource(data);
        setFile("index.html");
        setCode(data.files["index.html"]);
        return;
      }
      setSite(data);
      setSource(undefined);
      setPassword("");
      setHost(data.host);
      setPolicy(data.policy);
      setEnabled(data.enabled);
      setLocked(data.protected);
      setLive(!data.draft);
      setNote(message);
      setKey((k) => k + 1);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy("");
    }
  };
  useEffect(() => {
    void change("inspect");
  }, []);
  useEffect(() => {
    const name = site?.host;
    if (!active || !site?.enabled || !name || !site.server_ip || site.domain_status === "ready")
      return;
    const poll = window.setInterval(async () => {
      try {
        const data = await api(endpoint, { action: "domain_status", host: name });
        setSite((old) =>
          old?.host === name ? { ...old, domain_status: data.domain_status, hosts: data.hosts } : old,
        );
      } catch {
        // The next check recovers from a brief connection loss. Keep local edits.
      }
    }, 10000);
    return () => window.clearInterval(poll);
  }, [active, site?.enabled, site?.host, site?.server_ip, site?.domain_status]);
  if (!site)
    return error ? (
      <>
        <Notice>{error}</Notice>
        <Button onClick={() => change("inspect")}>重新读取</Button>
      </>
    ) : (
      <Loading />
    );
  const dirty =
    host !== site.host ||
    enabled !== site.enabled ||
    policy !== site.policy ||
    locked !== site.protected ||
    !!password;
  const save = (rotate = false) =>
    change(
      "save",
      {
        enabled,
        host: host.trim(),
        policy,
        rotate,
        ...(locked ? (password ? { password } : {}) : { password: "" }),
      },
      "网站设置已保存",
    );
  const path = live ? site.public_path : site.preview_path;
  const url = live ? site.public_url : site.preview_url;
  const copying = async () => {
    if (!url) return;
    try {
      await navigator.clipboard.writeText(new URL(url, location.origin).href);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("复制失败，请在新窗口打开后复制地址。");
    }
  };
  const viewing = live ? site.live : site.draft;
  const version = site.history.find((v) => v.number === viewing);
  return (
    <div className="sites-page">
      <Notice>{!source && error}</Notice>
      <Notice tone="success">{note}</Notice>
      <div className="site-layout">
        <aside>
          <Section
            title={group.name}
            action={
              <Badge tone={site.enabled ? "success" : "neutral"}>
                {site.enabled ? "已开启" : "未开启"}
              </Badge>
            }
          >
            <div className="site-config">
              <Toggle
                label="开启群网站"
                checked={enabled}
                onChange={setEnabled}
                description="全体群员都能对话编辑。关闭后所有链接停止访问，版本保留。"
              />
              <Field
                label="独立域名"
                hint={site.server_ip
                  ? `将域名的 A 记录指向 ${site.server_ip}，保存后自动开通 HTTPS。留空使用随机链接。`
                  : "留空使用随机链接。此服务器需先手动接入域名和 HTTPS。"}
              >
                <input
                  type="text"
                  value={host}
                  placeholder="club.example.org"
                  autoCapitalize="none"
                  spellCheck={false}
                  onChange={(e) => setHost(e.target.value)}
                />
              </Field>
              {site.enabled && site.host && site.host === host.trim() && (
                <div className="site-domain-status" role="status">
                  {site.domain_status === "ready" ? (
                    <>
                      <a href={`https://${site.host}/`} target="_blank" rel="noreferrer">
                        HTTPS 已就绪 · 打开网站 <ArrowUpRight size={13} />
                      </a>
                      {!site.live && <small>首次发布前，访客只看到内置示例页。草稿不会公开。</small>}
                    </>
                  ) : (
                    <small>
                      {({
                        pending: "正在检查域名并申请证书，完成后这里会自动更新。",
                        dns: "等待解析生效。请检查 A 记录，移除冲突的 AAAA 记录并关闭代理。",
                        conflict: "此域名已由其他站点使用，请更换域名。",
                        failed: "HTTPS 暂未开通。请检查 80 端口和 DNS，服务器稍后会自动重试。",
                        offline: "域名服务未响应，请检查服务器上的自动接入服务。",
                        manual: "等待服务器接入此域名。",
                      } as Record<string, string>)[site.domain_status || "manual"]}
                    </small>
                  )}
                </div>
              )}
              {site.hosts?.length > 0 && (
                <div className="site-hosts">
                  已接入{" "}
                  {site.hosts.map((h) => (
                    <button key={h} type="button" onClick={() => setHost(h)}>
                      {h}
                    </button>
                  ))}
                </div>
              )}
              <Field
                label="群聊发布方式"
                hint={
                  policy === "confirm"
                    ? "群里先看草稿，另发消息明确同意上线即可。"
                    : "群友说完需求，改好就上线并回网址。明确说先预览时只存草稿。"
                }
              >
                <select
                  value={policy}
                  onChange={(e) => setPolicy(e.target.value)}
                >
                  <option value="auto">修改后自动发布</option>
                  <option value="confirm">先预览，确认后发布</option>
                </select>
              </Field>
              <Toggle
                label="访问需要密码"
                description="保护分享链接和正式网页，不影响群内编辑。"
                checked={locked}
                onChange={(v) => {
                  setLocked(v);
                  setPassword("");
                }}
              />
              {locked && (
                <Field label="网页访问密码">
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={password}
                    maxLength={96}
                    placeholder={
                      site.protected ? "留空沿用当前密码" : "至少 8 位"
                    }
                    onChange={(e) => setPassword(e.target.value)}
                  />
                </Field>
              )}
              <Button
                kind="primary"
                busy={busy === "save"}
                disabled={
                  !!busy ||
                  !dirty ||
                  (locked &&
                    (!site.protected || !!password) &&
                    password.length < 8)
                }
                onClick={() => save()}
              >
                保存网站设置
              </Button>
              {(site.draft || site.live) && site.enabled && !site.host ? (
                <Button
                  kind="ghost"
                  disabled={!!busy || dirty}
                  onClick={() => {
                    if (
                      window.confirm("更新后之前复制的所有随机链接都会失效。")
                    )
                      void save(true);
                  }}
                >
                  更换分享链接
                </Button>
              ) : null}
            </div>
          </Section>
          <Section title="用量">
            <div className="site-counts">
              <span>{site.count} 次改动</span>
              <span>{site.views} 次访问</span>
            </div>
            <progress
              value={site.used}
              max={site.limit}
              aria-label="网站存储用量"
            />
            <small>
              {size(site.used)} / {size(site.limit)} · 最多保留 20 版
            </small>
          </Section>
        </aside>
        <div className="site-content">
          <div className="site-toolbar">
            <h2>网页预览</h2>
            <div className="site-buttons">
              {site.enabled && site.draft > 0 && site.live > 0 && (
                <select
                  aria-label="查看版本"
                  value={live ? "live" : "draft"}
                  onChange={(e) => setLive(e.target.value === "live")}
                >
                  <option value="draft">草稿 v{site.draft}</option>
                  <option value="live">线上 v{site.live}</option>
                </select>
              )}
              {path && (
                <Button
                  title={mobile ? "桌面宽度" : "手机宽度"}
                  aria-label={mobile ? "桌面宽度" : "手机宽度"}
                  kind="ghost"
                  onClick={() => setMobile(!mobile)}
                >
                  {mobile ? <Laptop size={16} /> : <Smartphone size={16} />}
                </Button>
              )}
              <Button
                kind="ghost"
                title="刷新网站"
                aria-label="刷新网站"
                disabled={!!busy}
                onClick={() => {
                  if (!dirty || window.confirm("刷新会放弃未保存的网站设置。"))
                    void change("inspect");
                }}
              >
                <RefreshCw size={16} />
              </Button>
            </div>
          </div>
          {path && url ? (
            <div className="site-browser">
              <div className="site-address">
                <Badge tone={live ? "success" : "neutral"}>
                  {live ? "线上" : "草稿"} v{viewing}
                </Badge>
                <a href={url} target="_blank" rel="noreferrer">
                  {new URL(url, location.origin).host}
                  <ArrowUpRight size={14} />
                </a>
                <Button kind="ghost" onClick={copying}>
                  {copied ? <Check size={14} /> : <Copy size={14} />}
                  {copied ? "已复制" : "复制链接"}
                </Button>
              </div>
              <div className={mobile ? "site-frame compact" : "site-frame"}>
                {active && (
                  <iframe
                    key={key}
                    sandbox="allow-scripts"
                    referrerPolicy="no-referrer"
                    title="当前网站"
                    src={"/api/sites" + path}
                  />
                )}
              </div>
            </div>
          ) : (
            <div className="site-start">
              <Globe2 size={32} strokeWidth={1.4} />
              <h2>
                {!site.enabled ? "这个群还没有开启网站" : "准备好第一版了吗？"}
              </h2>
              <p>
                {site.enabled
                  ? "可以从示例开始，也可以直接在群里说想做什么。"
                  : "打开群网站开关并保存设置，之后就能在这里预览。"}
              </p>
              {site.enabled && (
                <Button
                  disabled={!!busy || dirty}
                  busy={busy === "starter"}
                  onClick={() =>
                    change("starter", {}, "已创建示例草稿，后续修改发布后才会公开。")
                  }
                >
                  创建示例草稿
                </Button>
              )}
            </div>
          )}
          {path && (
            <div className="site-toolbar site-actions">
              <Button
                disabled={!!busy || dirty}
                onClick={() => change("source", { number: viewing })}
              >
                <Code2 size={16} />
                查看源码
              </Button>
              <div className="site-buttons">
                {!live && (
                  <>
                    <Button
                      kind="ghost"
                      disabled={!!busy || dirty}
                      onClick={() => {
                        if (window.confirm("放弃当前草稿？线上版本不变。"))
                          void change(
                            "discard",
                            { number: site.draft },
                            "已放弃草稿",
                          );
                      }}
                    >
                      放弃草稿
                    </Button>
                    <Button
                      kind="primary"
                      disabled={!!busy || dirty}
                      onClick={() =>
                        change(
                          "publish",
                          { number: site.draft },
                          "已发布 v" + site.draft,
                        )
                      }
                    >
                      发布 v{site.draft}
                    </Button>
                  </>
                )}
              </div>
            </div>
          )}
          <div className="site-prompt">
            <strong>{site.coder ? "Codex 编程" : "群聊编辑"}</strong>
            <span>
              {version
                ? "例：把网站上的按钮改成深蓝色，手机上排成一列。"
                : "例：帮群里做一个放映室网站，能随机抽电影，先给我看预览。"}
            </span>
          </div>
          <Section
            title="版本记录"
            description="恢复后先生成草稿，确认发布才会替换线上页。"
          >
            {!site.history.length ? (
              <Empty title="暂无改动" />
            ) : (
              site.history.map((v) => (
                <div className="site-version" key={v.number}>
                  <History size={16} />
                  <div>
                    <strong>
                      v{v.number}　{v.summary}
                    </strong>
                    <small>
                      {v.author === "console" ? "后台" : v.author} ·{" "}
                      {time(v.updated)}{" "}
                      {v.number === site.live
                        ? " · 线上"
                        : v.number === site.draft
                          ? " · 草稿"
                          : v.released
                            ? " · 曾发布"
                            : ""}
                    </small>
                  </div>
                  <Button
                    kind="ghost"
                    disabled={!!busy}
                    aria-label={"下载 v" + v.number + " 源码"}
                    title="下载 ZIP"
                    onClick={() => change("export", { number: v.number })}
                  >
                    <Download size={16} />
                  </Button>
                  <Button
                    disabled={
                      dirty ||
                      !!busy ||
                      !site.enabled ||
                      v.number === site.live ||
                      v.number === site.draft
                    }
                    onClick={() =>
                      change(
                        "rollback",
                        { number: v.number },
                        "已恢复为草稿，请预览后发布。",
                      )
                    }
                  >
                    恢复
                  </Button>
                </div>
              ))
            )}
          </Section>
        </div>
      </div>
      <Drawer
        title={"网站源码 · v" + source?.number}
        open={!!source}
        onOpenChange={(open) => {
          if (
            !open &&
            (!source ||
              code === source.files[file] ||
              window.confirm("放弃未保存的源码修改？"))
          )
            setSource(undefined);
        }}
        description="修改只保存为草稿。下载 ZIP 可获取全部源码和图片。"
      >
        {source && (
          <div className="site-config">
            <Notice>{error}</Notice>
            <Field label="源文件">
              <select
                value={file}
                onChange={(e) => {
                  if (
                    code === source.files[file] ||
                    window.confirm("切换文件将放弃未保存的修改。")
                  ) {
                    setFile(e.target.value);
                    setCode(source.files[e.target.value]);
                  }
                }}
              >
                {Object.keys(source.files).map((f) => (
                  <option key={f}>{f}</option>
                ))}
              </select>
            </Field>
            <textarea
              className="site-code"
              aria-label="源代码"
              spellCheck={false}
              value={code}
              readOnly={!!site.draft && source.number !== site.draft}
              onChange={(e) => setCode(e.target.value)}
            />
            {!!site.draft && source.number !== site.draft ? (
              <small>已有草稿，请切换到草稿版本进行编辑。</small>
            ) : (
              <Button
                kind="primary"
                disabled={!!busy || code === source.files[file]}
                onClick={() =>
                  change(
                    "edit",
                    {
                      summary: "修改 " + file,
                      edits: [{ path: file, content: code }],
                    },
                    "源码已保存到草稿",
                  )
                }
              >
                保存为草稿
              </Button>
            )}
            <Button
              disabled={!!busy}
              onClick={() => change("export", { number: source.number })}
            >
              <Download size={16} />
              下载 ZIP
            </Button>
          </div>
        )}
      </Drawer>
    </div>
  );
}
