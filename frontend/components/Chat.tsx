"use client"

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react"

type Message = { id: string; role: "user" | "bot"; type: "text" | "image"; content: string }
type ChatCard = { id: string; role: "user" | "bot"; texts: string[]; image?: string }
type PendingFile = { path: string; name: string; source: string; folder_name: string }
type IndexedReport = { source_file: string; report_year?: number | string; report_period?: string; label: string }
type IndexedCompany = { company_name: string; ticker?: string; reports?: IndexedReport[] }
type ProcessResult = {
  processed?: Array<{ source_file?: string; company_name?: string }>
  skipped?: Array<{ source_file?: string }>
  errors?: Array<{ file_path?: string; error?: string }>
  pending_count?: number
}

const avatarLabels: Record<Message["role"], string> = { user: "你", bot: "FR" }

export default function Chat() {
  const backendUrl = process.env.NEXT_PUBLIC_AGENT_BACKEND_URL || "http://127.0.0.1:8001"
  const [messages, setMessages] = useState<Message[]>([])
  const [input, setInput] = useState("")
  const [loading, setLoading] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [processing, setProcessing] = useState(false)
  const [files, setFiles] = useState<FileList | null>(null)
  const [pendingCount, setPendingCount] = useState(0)
  const [pendingFiles, setPendingFiles] = useState<PendingFile[]>([])
  const [indexedCompanies, setIndexedCompanies] = useState<IndexedCompany[]>([])
  const [showJumpToBottom, setShowJumpToBottom] = useState(false)
  const messagesRef = useRef<HTMLDivElement | null>(null)

  const isNearBottom = useCallback((el: HTMLDivElement) => {
    return el.scrollHeight - el.scrollTop - el.clientHeight < 96
  }, [])

  const updateScrollAffordance = useCallback(() => {
    const el = messagesRef.current
    if (!el) return
    setShowJumpToBottom(!isNearBottom(el))
  }, [isNearBottom])

  const scrollToBottom = useCallback(() => {
    const el = messagesRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" })
    setShowJumpToBottom(false)
  }, [])

  const append = useCallback(
    (msg: Message) => {
      setMessages((prev) => [...prev, msg])
      requestAnimationFrame(scrollToBottom)
    },
    [scrollToBottom]
  )

  const refreshPending = useCallback(async () => {
    try {
      const response = await fetch(`${backendUrl}/files/pending`, { cache: "no-store" })
      const data = await response.json()
      const files: PendingFile[] = Array.isArray(data?.files) ? data.files : []
      setPendingFiles(files)
      setPendingCount(files.length)
    } catch {
      setPendingFiles([])
      setPendingCount(0)
    }
  }, [backendUrl])

  const refreshIndexed = useCallback(async () => {
    try {
      const response = await fetch(`${backendUrl}/files/indexed`, { cache: "no-store" })
      const data = await response.json()
      const companies: IndexedCompany[] = Array.isArray(data?.companies) ? data.companies : []
      setIndexedCompanies(companies.filter((item) => item.company_name))
    } catch {
      setIndexedCompanies([])
    }
  }, [backendUrl])

  useEffect(() => {
    void refreshPending()
    void refreshIndexed()
  }, [refreshIndexed, refreshPending])

  const cards = useMemo<ChatCard[]>(() => {
    const grouped: ChatCard[] = []
    for (const message of messages) {
      const last = grouped[grouped.length - 1]
      if (message.role === "bot" && last?.role === "bot") {
        if (message.type === "image" && !last.image) {
          last.image = message.content
          continue
        }
        if (message.type === "text") {
          last.texts.push(message.content)
          continue
        }
      }
      grouped.push({
        id: message.id,
        role: message.role,
        texts: message.type === "text" ? [message.content] : [],
        image: message.type === "image" ? message.content : undefined,
      })
    }
    return grouped
  }, [messages])

  useEffect(() => {
    requestAnimationFrame(updateScrollAffordance)
  }, [cards.length, updateScrollAffordance])

  const selectedFileNames = useMemo(() => {
    if (!files || files.length === 0) return "尚未选择文件"
    const names = Array.from(files).map((file) => file.name)
    if (names.length <= 2) return names.join("、")
    return `${names.slice(0, 2).join("、")} 等 ${names.length} 个文件`
  }, [files])

  const handleUpload = useCallback(async () => {
    if (!files || files.length === 0 || uploading) return

    setUploading(true)
    const formData = new FormData()
    Array.from(files).forEach((file) => formData.append("files", file, file.name))

    try {
      const res = await fetch("/api/upload", { method: "POST", body: formData })
      const data = await res.json()
      if (!res.ok) throw new Error(data?.error || "上传失败。")

      const uploaded: string[] = Array.isArray(data.files) ? data.files : []
      append({
        id: `${Date.now()}-upload-success`,
        role: "bot",
        type: "text",
        content: `已上传 ${uploaded.length} 个文件：${uploaded.join("、") || "无"}\n文件暂未入库，请点击“处理待入库文件”。`,
      })
      setFiles(null)
      await refreshPending()
    } catch (error) {
      append({
        id: `${Date.now()}-upload-error`,
        role: "bot",
        type: "text",
        content: `上传失败：${String(error)}`,
      })
    } finally {
      setUploading(false)
    }
  }, [append, files, refreshPending, uploading])

  const handleProcessPending = useCallback(async () => {
    if (processing) return
    setProcessing(true)
    try {
      const response = await fetch(`${backendUrl}/files/process`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ files: [] }),
      })
      const data = (await response.json()) as ProcessResult
      const processed = Array.isArray(data.processed) ? data.processed : []
      const skipped = Array.isArray(data.skipped) ? data.skipped : []
      const errors = Array.isArray(data.errors) ? data.errors : []

      const lines = [`本次处理完成：成功 ${processed.length} 个，跳过 ${skipped.length} 个，失败 ${errors.length} 个。`]
      if (processed.length > 0) {
        lines.push(`已处理：${processed.map((item) => item.source_file || item.company_name || "未知文件").join("、")}`)
      }
      if (errors.length > 0) {
        lines.push(`失败：${errors.map((item) => `${item.file_path || "未知文件"}: ${item.error || "未知错误"}`).join("；")}`)
      }
      append({ id: `${Date.now()}-process`, role: "bot", type: "text", content: lines.join("\n") })
      await refreshPending()
      await refreshIndexed()
    } catch (error) {
      append({
        id: `${Date.now()}-process-error`,
        role: "bot",
        type: "text",
        content: `处理失败：${String(error)}`,
      })
    } finally {
      setProcessing(false)
    }
  }, [append, backendUrl, processing, refreshIndexed, refreshPending])

  const handleSubmit = useCallback(async () => {
    const question = input.trim()
    if (!question || loading) return

    append({ id: `${Date.now()}-${Math.random()}`, role: "user", type: "text", content: question })
    setInput("")
    setLoading(true)

    try {
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question }),
      })
      const data = await res.json()
      const nextMessages = Array.isArray(data.messages) ? (data.messages as Message[]) : []
      if (!res.ok) throw new Error(data?.error || "后端返回错误。")
      nextMessages.forEach(append)
    } catch (error) {
      append({
        id: `${Date.now()}-error`,
        role: "bot",
        type: "text",
        content: `执行失败：${String(error)}`,
      })
    } finally {
      setLoading(false)
      await refreshPending()
    }
  }, [append, input, loading, refreshPending])

  const submitFromEvent = useCallback(
    async (event: FormEvent<HTMLFormElement>) => {
      event.preventDefault()
      await handleSubmit()
    },
    [handleSubmit]
  )

  const busyLabel = loading ? "正在生成回答" : uploading ? "正在上传文件" : "正在处理待入库文件"

  return (
    <section className="grid min-h-0 flex-1 grid-rows-[auto_minmax(0,1fr)] gap-4 overflow-hidden lg:grid-cols-[340px_minmax(0,1fr)] lg:grid-rows-1">
      <aside className="min-h-0 max-h-[34dvh] space-y-4 overflow-y-auto pr-1 lg:max-h-none">
        <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4 shadow-sm">
          <div className="mb-4 flex items-start justify-between gap-3">
            <div>
              <h2 className="text-base font-semibold text-[var(--ink)]">文件入库</h2>
              <p className="mt-1 text-sm leading-6 text-[var(--muted)]">上传财报后先进入待处理区，再执行解析、抽取与向量建库。</p>
            </div>
            <span className="rounded-md bg-[var(--accent-soft)] px-2 py-1 text-xs font-medium text-[var(--accent-strong)]">
              {pendingCount} 待处理
            </span>
          </div>

          <label className="block">
            <span className="mb-2 block text-xs font-medium text-[var(--muted)]">选择文件</span>
            <input
              type="file"
              multiple
              onChange={(event) => setFiles(event.target.files)}
              className="sr-only"
              id="report-files"
            />
            <span className="flex min-h-24 cursor-pointer flex-col justify-center rounded-lg border border-dashed border-[var(--line-strong)] bg-[var(--surface-subtle)] px-4 py-3 transition hover:border-[var(--accent)] hover:bg-white">
              <span className="text-sm font-medium text-[var(--ink)]">点击选择本地财报</span>
              <span className="mt-1 line-clamp-2 text-xs leading-5 text-[var(--muted)]">{selectedFileNames}</span>
            </span>
          </label>

          <div className="mt-4 grid gap-2">
            <button
              type="button"
              onClick={handleUpload}
              disabled={uploading || !files || files.length === 0}
              className="min-h-11 rounded-lg bg-[var(--ink)] px-4 text-sm font-medium text-white transition hover:bg-black disabled:cursor-not-allowed disabled:bg-[var(--surface-muted)] disabled:text-[var(--faint)]"
            >
              {uploading ? "上传中..." : "上传文件"}
            </button>
          </div>
        </div>

        <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4 shadow-sm">
          <div className="mb-3 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-[var(--ink)]">待处理列表</h3>
            <div className="flex items-center gap-3">
              <button type="button" onClick={refreshPending} className="text-xs font-medium text-[var(--accent-strong)] hover:underline">
                刷新
              </button>
            </div>
          </div>
          {pendingFiles.length > 0 ? (
            <div className="max-h-56 space-y-2 overflow-y-auto pr-1">
              {pendingFiles.map((file, index) => (
                <div key={`${file.path}-${index}`} className="rounded-lg border border-[var(--line)] bg-[var(--surface-subtle)] px-3 py-2">
                  <div className="truncate text-sm font-medium text-[var(--ink)]">{file.name}</div>
                  <div className="mt-1 text-xs text-[var(--muted)]">{file.folder_name}</div>
                </div>
              ))}
            </div>
          ) : (
            <div className="rounded-lg bg-[var(--surface-subtle)] px-3 py-6 text-center text-sm text-[var(--muted)]">
              暂无待入库文件
            </div>
          )}
          <button
            type="button"
            onClick={handleProcessPending}
            disabled={processing || pendingCount === 0}
            className="mt-3 min-h-11 w-full rounded-lg border border-[var(--line)] bg-white px-4 text-sm font-medium text-[var(--ink)] transition hover:border-[var(--accent)] hover:text-[var(--accent-strong)] disabled:cursor-not-allowed disabled:bg-[var(--surface-muted)] disabled:text-[var(--faint)]"
          >
            {processing ? "处理中..." : "处理待入库文件"}
          </button>
        </div>

        <div className="rounded-xl border border-[var(--line)] bg-[var(--surface)] p-4 shadow-sm">
          <div className="mb-3 flex items-center justify-between">
            <div>
              <h3 className="text-sm font-semibold text-[var(--ink)]">已入库财报</h3>
              <p className="mt-1 text-xs text-[var(--muted)]">按公司查看已嵌入的年份与报告类型。</p>
            </div>
            <button type="button" onClick={refreshIndexed} className="text-xs font-medium text-[var(--accent-strong)] hover:underline">
              刷新
            </button>
          </div>
          {indexedCompanies.length > 0 ? (
            <div className="chat-scrollbar max-h-64 space-y-2 overflow-y-auto pr-1">
              {indexedCompanies.map((company) => (
                <details
                  key={`${company.ticker || ""}-${company.company_name}`}
                  className="group rounded-lg border border-[var(--line)] bg-[var(--surface-subtle)] px-3 py-2"
                >
                  <summary className="flex cursor-pointer list-none items-center justify-between gap-3">
                    <span className="min-w-0">
                      <span className="block truncate text-sm font-medium text-[var(--ink)]">{company.company_name}</span>
                      <span className="mt-0.5 block text-xs text-[var(--faint)]">
                        {(company.reports || []).length} 份财报{company.ticker ? ` · ${company.ticker}` : ""}
                      </span>
                    </span>
                    <span className="shrink-0 text-xs text-[var(--faint)] transition group-open:rotate-90">›</span>
                  </summary>
                  <div className="mt-2 space-y-1 border-t border-[var(--line)] pt-2">
                    {(company.reports || []).map((report) => (
                      <div key={report.source_file} className="flex items-center justify-between gap-2 rounded-md bg-white px-2 py-1.5">
                        <span className="truncate text-xs font-medium text-[var(--ink)]">{report.label}</span>
                        <span className="shrink-0 text-[11px] text-[var(--faint)]">{report.report_period || "财报"}</span>
                      </div>
                    ))}
                  </div>
                </details>
              ))}
            </div>
          ) : (
            <div className="rounded-lg bg-[var(--surface-subtle)] px-3 py-6 text-center text-sm text-[var(--muted)]">
              暂无已入库财报
            </div>
          )}
        </div>
      </aside>

      <div className="flex h-full min-h-0 flex-col overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--surface)] shadow-sm">
        <div className="flex items-center justify-between gap-4 border-b border-[var(--line)] px-4 py-3 sm:px-5">
          <div>
            <h2 className="text-base font-semibold text-[var(--ink)]">对话交互</h2>
            <p className="mt-1 text-xs text-[var(--muted)]">可支持：公司财报下载、财务指标查询、财务分析、指标计算、图表生成。</p>
          </div>
          {(loading || uploading || processing) && (
            <div className="hidden items-center gap-2 rounded-md bg-[var(--surface-subtle)] px-3 py-2 text-xs text-[var(--muted)] sm:flex">
              <span className="h-2 w-2 animate-pulse rounded-full bg-[var(--accent)]" />
              {busyLabel}
            </div>
          )}
        </div>

        <div
          ref={messagesRef}
          onScroll={updateScrollAffordance}
          className="chat-scrollbar relative min-h-0 flex-1 overflow-y-auto bg-white px-4 py-5 sm:px-5"
        >
          {cards.length === 0 ? (
            <div className="flex h-full min-h-[360px] items-center justify-center">
              <div className="max-w-xl text-center">
                <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-xl border border-[var(--line)] bg-[var(--surface-subtle)] text-sm font-semibold text-[var(--accent)]">
                  FR
                </div>
                <h3 className="text-lg font-semibold text-[var(--ink)]">开始财报分析</h3>
                <p className="mt-2 text-sm leading-6 text-[var(--muted)]">
                  例如：下载平安银行 2024 年年报；分析贵州茅台近三年的营业收入、毛利率和现金流趋势。
                </p>
              </div>
            </div>
          ) : (
            <div className="space-y-6">
              {cards.map((card) => {
                const isUser = card.role === "user"
                const imageSrc = card.image ? (card.image.startsWith("http") ? card.image : `${backendUrl}/files/view?path=${encodeURIComponent(card.image)}`) : ""
                return (
                  <article key={card.id} className={`flex items-start gap-3 ${isUser ? "flex-row-reverse" : ""}`}>
                    <span
                      className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg text-xs font-semibold ${
                        isUser ? "bg-[var(--ink)] text-white" : "border border-[var(--line)] bg-[var(--surface-subtle)] text-[var(--accent)]"
                      }`}
                    >
                      {avatarLabels[card.role]}
                    </span>
                    <div className={`max-w-[86%] space-y-1 ${isUser ? "items-end text-right" : ""}`}>
                      <div className="text-xs font-medium text-[var(--faint)]">{isUser ? "你" : "FinReport"}</div>
                      <div
                        className={`rounded-xl px-4 py-3 text-sm leading-6 shadow-sm ${
                          isUser
                            ? "bg-[var(--ink)] text-white"
                            : "border border-[var(--line)] bg-[var(--surface-subtle)] text-[var(--ink)]"
                        }`}
                      >
                        {card.image ? (
                          <div className="mb-3 overflow-hidden rounded-lg border border-[var(--line)] bg-white p-2">
                            <img src={imageSrc} alt="图表结果" className="h-auto w-full rounded-md object-contain" loading="lazy" />
                          </div>
                        ) : null}
                        <div className="space-y-2">
                          {card.texts.map((text, index) => (
                            <p key={`${card.id}-${index}`} className="whitespace-pre-wrap">
                              {text}
                            </p>
                          ))}
                        </div>
                      </div>
                    </div>
                  </article>
                )
              })}
              {(loading || uploading || processing) && (
                <div className="flex items-center gap-2 text-sm text-[var(--muted)]">
                  <span className="h-2 w-2 animate-pulse rounded-full bg-[var(--accent)]" />
                  {busyLabel}
                </div>
              )}
            </div>
          )}
          {showJumpToBottom && (
            <button
              type="button"
              onClick={scrollToBottom}
              className="sticky bottom-3 left-1/2 z-10 mx-auto mt-4 flex min-h-10 -translate-x-1/2 items-center justify-center rounded-full border border-[var(--line)] bg-[var(--surface)] px-4 text-xs font-medium text-[var(--ink)] shadow-md transition hover:border-[var(--accent)] hover:text-[var(--accent-strong)]"
            >
              回到底部
            </button>
          )}
        </div>

        <form onSubmit={submitFromEvent} className="border-t border-[var(--line)] bg-[var(--surface-subtle)] p-4 sm:p-5">
          <div className="rounded-xl border border-[var(--line)] bg-white p-2 shadow-sm transition focus-within:border-[var(--accent)]">
            <textarea
              value={input}
              onChange={(event) => setInput(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault()
                  void handleSubmit()
                }
              }}
              rows={3}
              placeholder="输入问题，Shift + Enter 换行"
              className="min-h-24 w-full resize-none bg-transparent px-3 py-2 text-sm leading-6 text-[var(--ink)] placeholder:text-[var(--faint)] focus:outline-none"
            />
            <div className="flex items-center justify-between gap-3 border-t border-[var(--line)] px-2 pt-2">
              <span className="text-xs text-[var(--muted)]">Enter 发送，Shift + Enter 换行</span>
              <button
                type="submit"
                disabled={loading || uploading || processing || input.trim().length === 0}
                className="min-h-10 rounded-lg bg-[var(--accent-strong)] px-4 text-sm font-medium text-white transition hover:bg-[var(--accent)] disabled:cursor-not-allowed disabled:bg-[var(--surface-muted)] disabled:text-[var(--faint)]"
              >
                {loading ? "生成中..." : "发送"}
              </button>
            </div>
          </div>
        </form>
      </div>
    </section>
  )
}
