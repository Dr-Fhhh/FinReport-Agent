import Chat from "../components/Chat"

export default function Home() {
  return (
    <main className="h-dvh overflow-hidden bg-[var(--app-bg)] px-4 py-4 text-[var(--ink)] sm:px-6 lg:px-8">
      <div className="mx-auto flex h-full min-h-0 w-full max-w-7xl flex-col">
        <header className="mb-4 flex shrink-0 flex-col gap-3 border-b border-[var(--line)] pb-4 sm:flex-row sm:items-end sm:justify-between">
          <div className="space-y-2">
            <div className="flex items-center gap-3">
              <span className="flex h-9 w-9 items-center justify-center rounded-lg border border-[var(--line)] bg-white text-sm font-semibold text-[var(--accent)] shadow-sm">
                FR
              </span>
              <span className="text-sm font-medium text-[var(--muted)]">财报分析工作台 - 版本1.0</span>
            </div>
            <div>
              <h1 className="text-2xl font-semibold tracking-normal text-[var(--ink)] sm:text-3xl">
                FinReport Agent
              </h1>
              <p className="mt-2 max-w-4xl text-sm leading-6 text-[var(--muted)]">
                面向 A 股财报的检索、解析与问答助手。上传或下载报告后入库，再围绕财务指标、经营趋势和图表结果进行分析。
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 rounded-lg border border-[var(--line)] bg-white px-3 py-2 text-xs text-[var(--muted)] shadow-sm">
            <span className="h-2 w-2 rounded-full bg-[var(--success)]" />
            本地数据库服务
          </div>
        </header>

        <Chat />
      </div>
    </main>
  )
}
