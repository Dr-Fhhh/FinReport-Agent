import { NextResponse } from "next/server"
import { promises as fs } from "fs"
import path from "path"

export const runtime = "nodejs"
export const dynamic = "force-dynamic"

export async function POST(req: Request) {
  try {
    const formData = await req.formData()
    const uploads = formData.getAll("files").filter((item): item is File => item instanceof File && item.size > 0)

    if (uploads.length === 0) {
      return NextResponse.json({ error: "没有可上传的文件。" }, { status: 400 })
    }

    const targetDir = path.resolve(process.cwd(), "..", "backend", "database", "files", "_pending", "uploads")
    await fs.mkdir(targetDir, { recursive: true })

    const saved: { name: string; absolutePath: string }[] = []
    for (const file of uploads) {
      const arrayBuffer = await file.arrayBuffer()
      const buffer = Buffer.from(arrayBuffer)
      const original = path.basename(file.name)
      const safeName = original.replace(/[<>:"/\\|?*]/g, "").replace(/[\u0000-\u001F]/g, "").trim() || `upload_${Date.now()}`
      const destination = path.join(targetDir, safeName)
      await fs.writeFile(destination, buffer)
      saved.push({ name: safeName, absolutePath: destination })
    }

    return NextResponse.json({
      files: saved.map((item) => item.name),
      filePaths: saved.map((item) => item.absolutePath),
    })
  } catch (error) {
    console.error("Upload failed", error)
    return NextResponse.json({ error: "上传失败，请稍后重试。" }, { status: 500 })
  }
}
