import { NextResponse } from "next/server"

const backendUrl = process.env.AGENT_BACKEND_URL || "http://127.0.0.1:8001"

export async function POST(req: Request) {
  let question = "untitled topic"
  try {
    const body = await req.json()
    if (body?.question) question = String(body.question)
  } catch (error) {
    console.warn("Failed to parse chat request body", error)
  }

  let upstream: Response
  try {
    upstream = await fetch(`${backendUrl}/chat/nonstream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
      cache: "no-store",
    })
  } catch (error) {
    console.error("Error calling agent backend", error)
    return NextResponse.json({ error: "无法连接到智能体后端。" }, { status: 502 })
  }

  if (!upstream.ok) {
    return NextResponse.json({ error: "智能体后端返回了错误状态。" }, { status: upstream.status })
  }

  try {
    const payload = await upstream.json()
    if (payload && Array.isArray(payload.messages)) return NextResponse.json(payload)

    const makeMsg = (content: string) => ({
      id: `${Date.now()}-adapted`,
      role: "bot",
      type: "text",
      content,
    })

    if (payload && typeof payload.answer === "string") {
      const parts: string[] = []
      if (Array.isArray(payload.tasks) && payload.tasks.length > 0) {
        const tasksList = payload.tasks
          .map((task: any) => task?.description || task?.desc || JSON.stringify(task))
          .join("\n- ")
        parts.push(`任务规划：\n- ${tasksList}`)
      }
      if (Array.isArray(payload.tools) && payload.tools.length > 0) {
        parts.push(`工具调用摘要：\n${payload.tools.join("\n\n")}`)
      }
      parts.push(payload.answer)
      return NextResponse.json({ messages: parts.map(makeMsg) })
    }

    return NextResponse.json({ messages: [makeMsg(JSON.stringify(payload, null, 2))] })
  } catch (error) {
    console.error("Invalid JSON from agent backend", error)
    return NextResponse.json({ error: "智能体后端返回了无效 JSON。" }, { status: 502 })
  }
}
