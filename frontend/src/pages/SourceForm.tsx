import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { sourcesApi, type SourceCreate } from "../api/sources";
import { conferenceApi, type ConferenceStatus } from "../api/conference";
import { utcToJst } from "../utils/timezone";

const ARXIV_CATEGORY_PRESETS: { id: string; desc: string }[] = [
  { id: "cs.AI",   desc: "Artificial Intelligence" },
  { id: "cs.LG",   desc: "Machine Learning" },
  { id: "cs.NE",   desc: "Neural and Evolutionary Computing" },
  { id: "cs.CV",   desc: "Computer Vision and Pattern Recognition" },
  { id: "cs.CL",   desc: "Computation and Language" },
  { id: "cs.IR",   desc: "Information Retrieval" },
  { id: "cs.GR",   desc: "Graphics" },
  { id: "cs.RO",   desc: "Robotics" },
  { id: "cs.MA",   desc: "Multiagent Systems" },
];

const ARXIV_CAT_PATTERN = /^[a-z-]+\.[A-Z]{2,}$/;

const CONFERENCE_OPTIONS = [
  "CVPR2027", "CVPR2026", "CVPR2025",
  "ICCV2027", "ICCV2025", "ICCV2023",
  "ECCV2026", "ECCV2024",
  "ICLR2027", "ICLR2026", "ICLR2025",
  "NeurIPS2026", "NeurIPS2025", "NeurIPS2024",
  "ICML2027", "ICML2026", "ICML2025", "ICML2024",
];

type FormInterest = {
  arxiv_categories: string[];
  keywords: string[];
};

const DEFAULT_INTEREST: FormInterest = {
  arxiv_categories: [],
  keywords: [],
};

export default function SourceForm() {
  const { id } = useParams<{ id?: string }>();
  const navigate = useNavigate();
  const isEdit = id !== undefined && id !== "new";

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [dedupEnabled, setDedupEnabled] = useState(true);
  const [scheduleFrequency, setScheduleFrequency] = useState(1);
  const [emailTo, setEmailTo] = useState("");
  const [maxResults, setMaxResults] = useState(5);
  const [period, setPeriod] = useState(60);
  const [googleDriveFolderId, setGoogleDriveFolderId] = useState("");
  const [citationFilterEnabled, setCitationFilterEnabled] = useState(false);
  const [citationTopMultiplier, setCitationTopMultiplier] = useState(10);
  const [llmPrompt, setLlmPrompt] = useState("");
  const [interest, setInterest] = useState<FormInterest>(DEFAULT_INTEREST);
  const [keywordInput, setKeywordInput] = useState("");
  const [customCatInput, setCustomCatInput] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [sourceType, setSourceType] = useState<"arxiv" | "conference">("arxiv");
  const [conferenceName, setConferenceName] = useState("");
  const [confStatus, setConfStatus] = useState<ConferenceStatus | null>(null);
  const [syncing, setSyncing] = useState(false);

  useEffect(() => {
    if (!isEdit) return;
    sourcesApi.list().then((sources) => {
      const source = sources.find((s) => s.id === Number(id));
      if (!source) return;
      setName(source.name);
      setDescription(source.description);
      setEnabled(source.enabled);
      setDedupEnabled(source.dedup_enabled);
      setScheduleFrequency(source.schedule_frequency);
      setEmailTo(source.email_to);
      setMaxResults(source.max_results);
      setPeriod(source.period);
      setGoogleDriveFolderId(source.google_drive_folder_id ?? "");
      setCitationFilterEnabled(source.citation_filter_enabled);
      setCitationTopMultiplier(source.citation_top_multiplier);
      setLlmPrompt(source.llm_prompt ?? "");
      setSourceType(source.conference_name ? "conference" : "arxiv");
      setConferenceName(source.conference_name ?? "");
      if (source.interests.length > 0 && source.interests[0]) {
        const { id: _id, ...rest } = source.interests[0];
        setInterest({
          arxiv_categories: rest.arxiv_categories
            ? rest.arxiv_categories.split(",").map((s) => s.trim()).filter(Boolean)
            : [],
          keywords: rest.keywords
            ? rest.keywords.split(",").map((s) => s.trim()).filter(Boolean)
            : [],
        });
        setKeywordInput(rest.keywords);
      }
    });
  }, [id, isEdit]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);

    const data: SourceCreate = {
      name,
      description,
      enabled,
      dedup_enabled: dedupEnabled,
      schedule_frequency: scheduleFrequency,
      email_to: emailTo,
      max_results: maxResults,
      period,
      google_drive_folder_id: googleDriveFolderId || null,
      citation_filter_enabled: citationFilterEnabled,
      citation_top_multiplier: citationTopMultiplier,
      llm_prompt: llmPrompt || null,
      conference_name: sourceType === "conference" ? conferenceName || null : null,
      interests: [
        {
          arxiv_categories: sourceType === "arxiv" && !citationFilterEnabled ? interest.arxiv_categories.join(",") : "",
          keywords: keywordInput
            .split(",")
            .map((k) => k.trim())
            .filter(Boolean)
            .join(","),
        },
      ],
    };

    try {
      if (isEdit) {
        await sourcesApi.update(Number(id), data);
      } else {
        await sourcesApi.create(data);
      }
      navigate("/");
    } catch (e: unknown) {
      alert(e instanceof Error ? e.message : "保存に失敗しました");
    } finally {
      setSubmitting(false);
    }
  };

  // 学会名が変わったら同期状況を取得
  useEffect(() => {
    if (sourceType !== "conference" || !conferenceName) {
      setConfStatus(null);
      return;
    }
    conferenceApi.status(conferenceName).then(setConfStatus).catch(() => setConfStatus(null));
  }, [sourceType, conferenceName]);

  const handleSync = async () => {
    if (!conferenceName) return;
    setSyncing(true);
    try {
      await conferenceApi.sync(conferenceName);
      // バックグラウンド同期なので完了まで 5 秒おきにポーリング
      const poll = async () => {
        const status = await conferenceApi.status(conferenceName);
        setConfStatus(status);
        if (status.is_syncing) {
          setTimeout(poll, 5000);
        } else {
          setSyncing(false);
        }
      };
      setTimeout(poll, 3000);
    } catch (e: unknown) {
      alert(e instanceof Error ? e.message : "同期に失敗しました");
      setSyncing(false);
    }
  };

  const toggleCategory = (cat: string) => {
    setInterest((prev) => ({
      ...prev,
      arxiv_categories: prev.arxiv_categories.includes(cat)
        ? prev.arxiv_categories.filter((c) => c !== cat)
        : [...prev.arxiv_categories, cat],
    }));
  };

  const addCustomCategory = () => {
    const cat = customCatInput.trim();
    if (!ARXIV_CAT_PATTERN.test(cat)) {
      alert("カテゴリは「cs.LG」のような形式で入力してください");
      return;
    }
    if (interest.arxiv_categories.includes(cat)) {
      setCustomCatInput("");
      return;
    }
    setInterest((prev) => ({
      ...prev,
      arxiv_categories: [...prev.arxiv_categories, cat],
    }));
    setCustomCatInput("");
  };

  return (
    <div style={{ maxWidth: "600px" }}>
      <h1>{isEdit ? "配信設定の編集" : "新規配信設定"}</h1>
      <form onSubmit={handleSubmit}>
        <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
          <legend>基本設定</legend>
          <div style={{ marginBottom: "8px" }}>
            <label>配信タイトル<br />
              <input value={name} onChange={(e) => setName(e.target.value)} required style={{ width: "100%" }} />
            </label>
          </div>
          <div style={{ marginBottom: "8px" }}>
            <label>説明<br />
              <input value={description} onChange={(e) => setDescription(e.target.value)} style={{ width: "100%" }} />
            </label>
          </div>
          <div style={{ marginBottom: "8px" }}>
            <label>
              <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
              {" "}有効
            </label>
          </div>
          <div style={{ marginBottom: "8px" }}>
            <label>
              <input type="checkbox" checked={dedupEnabled} onChange={(e) => setDedupEnabled(e.target.checked)} />
              {" "}一度配信した論文を除外する
            </label>
          </div>
        </fieldset>

        <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
          <legend>ソースタイプ</legend>
          <label>
            <input type="radio" name="sourceType" value="arxiv"
              checked={sourceType === "arxiv"} onChange={() => setSourceType("arxiv")} />
            {" "}arXiv
          </label>
          <label style={{ marginLeft: "16px" }}>
            <input type="radio" name="sourceType" value="conference"
              checked={sourceType === "conference"} onChange={() => setSourceType("conference")} />
            {" "}学会論文
          </label>
        </fieldset>

        {sourceType === "conference" && (
          <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
            <legend>学会設定</legend>
            <div style={{ marginBottom: "12px" }}>
              <label>学会名<br />
                <select
                  value={conferenceName}
                  onChange={(e) => setConferenceName(e.target.value)}
                  required={sourceType === "conference"}
                >
                  <option value="">選択してください</option>
                  {CONFERENCE_OPTIONS.map(c => <option key={c} value={c}>{c}</option>)}
                </select>
              </label>
            </div>
            {conferenceName && (
              <div style={{ background: "#f5f5f5", padding: "10px", borderRadius: "4px" }}>
                <div style={{ fontSize: "13px", marginBottom: "6px" }}>
                  {confStatus === null ? (
                    <span style={{ color: "#888" }}>同期状況を確認中...</span>
                  ) : confStatus.is_syncing ? (
                    <span style={{ color: "#a60" }}>
                      同期中... {confStatus.paper_count > 0 ? `（現在 ${confStatus.paper_count.toLocaleString()} 件保存済み）` : ""}
                    </span>
                  ) : confStatus.paper_count === 0 ? (
                    <span style={{ color: "#c00" }}>未同期（同期が必要です）</span>
                  ) : (
                    <span style={{ color: "#060" }}>
                      {confStatus.paper_count.toLocaleString()} 件キャッシュ済み
                      {confStatus.last_synced_at && (
                        <span style={{ color: "#666", marginLeft: "8px" }}>
                          （最終同期: {utcToJst(confStatus.last_synced_at)}）
                        </span>
                      )}
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  onClick={handleSync}
                  disabled={syncing}
                  style={{ fontSize: "13px" }}
                >
                  {syncing ? "同期中（数分かかります）..." : "同期する"}
                </button>
                <span style={{ fontSize: "11px", color: "#888", marginLeft: "8px" }}>
                  初回は CVF: 数分、OpenReview: 数十秒かかります
                </span>
              </div>
            )}
          </fieldset>
        )}

        <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
          <legend>スケジュール</legend>
          <div style={{ marginBottom: "8px" }}>
            <label>頻度<br />
              <select value={scheduleFrequency} onChange={(e) => setScheduleFrequency(Number(e.target.value))}>
                <option value={1}>毎日</option>
                <option value={2}>2日ごと</option>
                <option value={3}>3日ごと</option>
                <option value={5}>5日ごと</option>
                <option value={7}>週1回</option>
                <option value={14}>隔週</option>
                <option value={30}>月1回</option>
              </select>
            </label>
          </div>
          <p style={{ margin: "4px 0 0", fontSize: "12px", color: "#888" }}>
            配信時刻は毎朝7時固定です
          </p>
        </fieldset>

        <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
          <legend>詳細設定</legend>
          <div style={{ marginBottom: "8px" }}>
            <label>配信件数<br />
              <input type="number" min={1} max={200} value={maxResults} onChange={(e) => setMaxResults(Number(e.target.value))} />
            </label>
          </div>
          {sourceType === "arxiv" && (
            <div style={{ marginBottom: "8px" }}>
              <label>検索対象期間（日）<br />
                <input type="number" min={1} value={period} onChange={(e) => setPeriod(Number(e.target.value))} />
              </label>
            </div>
          )}
          {sourceType === "arxiv" && (
            <>
              <div style={{ marginBottom: "8px" }}>
                <label>
                  <input
                    type="checkbox"
                    checked={citationFilterEnabled}
                    onChange={(e) => setCitationFilterEnabled(e.target.checked)}
                  />
                  {" "}引用数上位を優先する
                </label>
              </div>
              {citationFilterEnabled && (
                <div style={{ marginBottom: "8px", marginLeft: "20px", padding: "8px", background: "#f9f9f9", borderRadius: "4px" }}>
                  <label>配信件数 ×{" "}
                    <input
                      type="number"
                      min={1}
                      max={500}
                      value={citationTopMultiplier}
                      onChange={(e) => setCitationTopMultiplier(Number(e.target.value))}
                      style={{ width: "50px" }}
                    />
                    {" "}件の中からランダムに配信する論文を選ぶ
                  </label>
                  <p style={{ margin: "4px 0 0", fontSize: "12px", color: "#888" }}>
                    例: 配信5件 × 100 = 上位500件からランダム選択（大きいほど長期間重複なく配信できます）
                  </p>
                </div>
              )}
            </>
          )}
          <div style={{ marginBottom: "8px" }}>
            <label>要約の追加指示（任意）<br />
              <textarea
                value={llmPrompt}
                onChange={(e) => setLlmPrompt(e.target.value)}
                placeholder="例: ロボティクスの実応用に関する視点を重視して要約してください"
                style={{ width: "100%", minHeight: "60px" }}
              />
            </label>
          </div>
        </fieldset>

        {sourceType === "arxiv" && !citationFilterEnabled && (
          <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
            <legend>興味設定</legend>
            <div style={{ marginBottom: "8px" }}>
              <label>arXivカテゴリ</label>
              <div style={{ display: "flex", flexDirection: "column", gap: "6px", marginTop: "6px" }}>
                {ARXIV_CATEGORY_PRESETS.map(({ id: cat, desc }) => (
                  <label key={cat} style={{ fontSize: "14px" }}>
                    <input
                      type="checkbox"
                      checked={interest.arxiv_categories.includes(cat)}
                      onChange={() => toggleCategory(cat)}
                    />
                    {" "}{cat}<span style={{ color: "#888", fontSize: "12px" }}> ({desc})</span>
                  </label>
                ))}
              </div>
              <div style={{ marginTop: "10px", fontSize: "12px", color: "#888", marginBottom: "4px" }}>カスタム追加</div>
              <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                <input
                  value={customCatInput}
                  onChange={(e) => setCustomCatInput(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), addCustomCategory())}
                  placeholder="例: cs.AI"
                  style={{ width: "140px" }}
                />
                <button type="button" onClick={addCustomCategory}>追加</button>
              </div>
              {interest.arxiv_categories.filter(
                (cat) => !ARXIV_CATEGORY_PRESETS.map((c) => c.id).includes(cat)
              ).length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: "6px", marginTop: "6px" }}>
                  {interest.arxiv_categories
                    .filter((cat) => !ARXIV_CATEGORY_PRESETS.map((c) => c.id).includes(cat))
                    .map((cat) => (
                      <span
                        key={cat}
                        style={{ background: "#eee", borderRadius: "4px", padding: "2px 8px", fontSize: "13px" }}
                      >
                        {cat}
                        <button
                          type="button"
                          onClick={() => toggleCategory(cat)}
                          style={{ marginLeft: "4px", background: "none", border: "none", cursor: "pointer", color: "#888" }}
                        >×</button>
                      </span>
                    ))}
                </div>
              )}
            </div>
            <div style={{ marginBottom: "8px" }}>
              <label>キーワード（カンマ区切り）<br />
                <input
                  value={keywordInput}
                  onChange={(e) => setKeywordInput(e.target.value)}
                  placeholder="例: diffusion,transformer"
                  style={{ width: "100%" }}
                />
              </label>
            </div>
          </fieldset>
        )}

        {sourceType === "arxiv" && citationFilterEnabled && (
          <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
            <legend>興味設定（引用数フィルタ用）</legend>
            <div style={{ marginBottom: "8px" }}>
              <label>キーワード（カンマ区切り）<br />
                <input
                  value={keywordInput}
                  onChange={(e) => setKeywordInput(e.target.value)}
                  placeholder="例: diffusion,transformer"
                  style={{ width: "100%" }}
                />
              </label>
              <p style={{ margin: "4px 0 0", fontSize: "12px", color: "#888" }}>
                Semantic Scholar をこのキーワードで検索します（arXiv カテゴリは使用しません）
              </p>
            </div>
          </fieldset>
        )}

        {sourceType === "conference" && (
          <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
            <legend>フィルタリング設定</legend>
            <label>キーワード（カンマ区切り）<br />
              <input
                value={keywordInput}
                onChange={(e) => setKeywordInput(e.target.value)}
                placeholder="例: diffusion,transformer,3DGS"
                style={{ width: "100%" }}
              />
            </label>
            <p style={{ margin: "4px 0 0", fontSize: "12px", color: "#888" }}>
              タイトルとアブストラクトでフィルタリングします
            </p>
          </fieldset>
        )}

        <fieldset style={{ marginBottom: "16px", padding: "12px" }}>
          <legend>通知設定</legend>
          <div style={{ marginBottom: "8px" }}>
            <label>通知先メールアドレス<br />
              <input type="email" value={emailTo} onChange={(e) => setEmailTo(e.target.value)} required style={{ width: "100%" }} />
            </label>
          </div>
          <div style={{ marginBottom: "8px" }}>
            <label>Google Drive フォルダID（任意）<br />
              <input value={googleDriveFolderId} onChange={(e) => setGoogleDriveFolderId(e.target.value)} style={{ width: "100%" }} />
            </label>
          </div>
        </fieldset>

        <div>
          <button type="submit" disabled={submitting}>
            {submitting ? "保存中..." : "保存"}
          </button>
          <button type="button" onClick={() => navigate("/")} style={{ marginLeft: "8px" }}>
            キャンセル
          </button>
        </div>
      </form>
    </div>
  );
}
