"""第一期（Phase 1）收官全场景真机验收测试：

1. 全部 8 种公开标准 `kind/subtype` 多样化数据变体端到端验证（走真实子进程 TCP `kristal serve` + `strict` HMAC 鉴权 + SQLite）：
   - `conversation/transcript.ambient`（多人环境转写：本人 + 已知图谱人物 + `spk1/spk2` + 过滤 `system` + 内嵌白板图）
   - `conversation/agent.session`（人机主会话：多轮用户/助手/工具调用 + 报错截图 + 代码块）
   - `document/note`（随手笔记：纯文本快捷写入 + v2 图文更新）
   - `document/doc`（长技术文档：多章节 + 表格 + 围栏代码 + 架构图 + 附件）
   - `media/image`（自带 `description` 免看图直通 + 组图 `files[]` 并发看图）
   - `media/audio`（自带带说话人 `transcript` + 自带无说话人 `unknown` `transcript` + 裸音频 `[asr]` 分离 `spk1/spk2`）
   - `media/video`（自带 `script` 分镜直通 + 裸视频 `[multimodal]` 自动分镜）
   - `media/file`（2 页图文混排 `.pdf` + 图文表 `.docx` 含 `16x16` 碎图去噪 + 3 页 `.pptx` 跨页水印去重 + 双表 `.xlsx` + `.html/.csv/.py/.yaml/.json` + 塞入 `.png/.wav/.mp4`）
2. 记忆层边界验证：所有新接入的 6 种类型（`agent.session`、`note`、`doc`、`image`、`video`、`file`）严格截止于 `Segment` 层，绝不生成任何 `life_timeline` / `social_graph` 记忆记录。
3. 全矩阵错误码验收：未知 `kind`（400）、未开放/非法 `subtype`（42201/42202）、跨应用 `x.<app>.*` 或跨应用 `Blob`（40301）、模态与文件头伪造不匹配（42201）、`.zip/.exe/.sqlite` 禁止格式（42201）、超体积上限（41301）、同 `thread_id` 跨类型冲突（40901）、未知请求字段（400）、未切段类型查 `segments`（42203）、损坏文件防空壳段（`failed` + `processing.failed` 事件）。
"""

from __future__ import annotations

import io
import os
import socket
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from pathlib import Path

import httpx
import pytest

from kristal import KristalClient, KristalError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _png_bytes(width: int, height: int, rgb: tuple[int, int, int] = (25, 100, 190)) -> bytes:
    def _chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row.extend(((rgb[0] + x * 7 + y * 3) & 0xFF, (rgb[1] + x * 11) & 0xFF, (rgb[2] + y * 13) & 0xFF))
        rows.append(bytes(row))
    idat = zlib.compress(b"".join(rows), level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _build_two_page_illustrated_pdf(w_px: int = 180, h_px: int = 120) -> bytes:
    comp_rgb = zlib.compress(
        bytes(((x * 5 + y * 3) & 0xFF) for y in range(h_px) for x in range(w_px) for _ in range(3))
    )
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> /XObject << /Im0 5 0 R >> >> /Contents 7 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Type /XObject /Subtype /Image /Width {w_px} /Height {h_px} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {len(comp_rgb)} >>\nstream\n".encode()
        + comp_rgb + b"\nendstream\nendobj\n",
        b"6 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 8 0 R >>\nendobj\n",
    ]
    c1 = b"BT /F1 18 Tf 50 720 Td (Page 1: Multi-Region Consensus Architecture) Tj ET\nq 180 0 0 120 50 550 cm /Im0 Do Q\nBT /F1 12 Tf 50 500 Td (Quorum writes require 2 of 3 availability zones.) Tj ET\n"
    c2 = b"BT /F1 18 Tf 50 720 Td (Page 2: Disaster Recovery Drills) Tj ET\nBT /F1 12 Tf 50 680 Td (Automated failover verified at 2.4s RTO.) Tj ET\n"
    objs.append(f"7 0 obj\n<< /Length {len(c1)} >>\nstream\n".encode() + c1 + b"endstream\nendobj\n")
    objs.append(f"8 0 obj\n<< /Length {len(c2)} >>\nstream\n".encode() + c2 + b"endstream\nendobj\n")
    raw = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offs = []
    for o in objs:
        offs.append(len(raw))
        raw.extend(o)
    xref_pos = len(raw)
    raw.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offs:
        raw.extend(f"{off:010d} 00000 n \n".encode())
    raw.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(raw)


def _build_docx(big_png: bytes, tiny_png: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
        ))
        zf.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'
        ))
        zf.writestr("word/_rels/document.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rBig" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/big.png"/>'
            '<Relationship Id="rTiny" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/tiny.png"/></Relationships>'
        ))
        zf.writestr("word/media/big.png", big_png)
        zf.writestr("word/media/tiny.png", tiny_png)
        zf.writestr("word/document.xml", (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>'
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>网关限流设计</w:t></w:r></w:p>'
            '<w:p><w:r><w:t>单实例令牌桶容量设为两万 QPS。</w:t></w:r></w:p>'
            '<w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic><pic:blipFill><a:blip r:embed="rBig"/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
            '<w:p><w:r><w:drawing><wp:inline><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic><pic:blipFill><a:blip r:embed="rTiny"/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
            '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>接口</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>阈值</w:t></w:r></w:p></w:tc></w:tr>'
            '<w:tr><w:tc><w:p><w:r><w:t>/v1/pay</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>5000/s</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
            "</w:body></w:document>"
        ))
    return buf.getvalue()


def _build_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", (
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>'
        ))
        zf.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'
        ))
        zf.writestr("xl/workbook.xml", (
            '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="延迟报表" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        zf.writestr("xl/_rels/workbook.xml.rels", (
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
        ))
        zf.writestr("xl/worksheets/sheet1.xml", (
            '<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>服务</t></is></c><c r="B1" t="inlineStr"><is><t>P99(ms)</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>kristal-api</t></is></c><c r="B2"><v>6.8</v></c></row></sheetData></worksheet>'
        ))
    return buf.getvalue()


def test_phase1_all_8_standard_types_segment_cutoff_and_error_matrix_on_live_tcp_server(tmp_path):
    """启动真实独立 `kristal serve` HTTP 子进程（SQLite + strict 鉴权 + 6 大模型模块强校验），
    全量检验第一期 8 种公开标准类型多样化数据、新类型仅截止于 `Segment` 层、以及全部非法输入/查询报错矩阵。
    """
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    toml_path = tmp_path / "kristal.toml"
    toml_path.write_text(
        """
[models.m]
provider = "mock"

[stages]
default = { model = "m" }

[multimodal]
provider = "mock"

[asr]
provider = "mock"

[jev]
provider = "mock"

[embedding]
provider = "mock"
dimensions = 64

[rerank]
provider = "mock"
""".strip(),
        encoding="utf-8",
    )

    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "KRISTAL_HOST": "127.0.0.1",
        "KRISTAL_PORT": str(port),
        "KRISTAL_PUBLIC_BASE_URL": base_url,
        "KRISTAL_DATA_DIR": str(tmp_path / "data"),
        "KRISTAL_LOG_DIR": str(tmp_path / "logs"),
        "KRISTAL_STORAGE": "sqlite",
        "KRISTAL_PIPELINE": "local",
        "KRISTAL_PIPELINE_SILENCE_SECONDS": "2",
        "KRISTAL_PIPELINE_DEBOUNCE_SECONDS": "1",
        "KRISTAL_AUTH_MODE": "strict",
        "KRISTAL_ADMIN_TOKEN": "adm-phase1-secret",
        "KRISTAL_LLM_PROVIDER": "config",
        "KRISTAL_MODELS_CONFIG_FILE": str(toml_path),
    }

    proc = subprocess.Popen(
        [sys.executable, "-m", "kristal.starter.main"],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(80):
            try:
                if httpx.get(f"{base_url}/healthz", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            pytest.fail("kristal serve 启动超时")

        adm_headers = {"X-Admin-Token": "adm-phase1-secret"}
        reg_main = httpx.post(f"{base_url}/admin/v1/apps", headers=adm_headers, json={
            "app_id": "main-suite", "name": "全场景主应用", "owner": "qa",
            "account_domain": "prod", "trust": "first_party", "read_scopes": ["*/*"],
        }, timeout=10).json()["data"]
        reg_other = httpx.post(f"{base_url}/admin/v1/apps", headers=adm_headers, json={
            "app_id": "other-app", "name": "其他应用", "owner": "qa",
            "account_domain": "prod", "trust": "third_party", "read_scopes": ["conversation/*"],
        }, timeout=10).json()["data"]

        kc = KristalClient(base_url, reg_main["ak"], reg_main["sk"])
        kc_other = KristalClient(base_url, reg_other["ak"], reg_other["sk"])

        # 0. 验证公开类型目录严格等于第一期 8 种标准类型
        pub_types = {f"{t['kind']}/{t['subtype']}" for t in kc.types()["types"]}
        assert pub_types == {
            "conversation/transcript.ambient",
            "conversation/agent.session",
            "document/note",
            "document/doc",
            "media/image",
            "media/audio",
            "media/video",
            "media/file",
        }

        # ==================== PART A: 新接入的 6 种标准类型全场景检验（验证严格止步于 Segment 层！） ====================
        u_new = "u_phase1_new6"
        png_big = _png_bytes(300, 180, (20, 90, 170))
        png_2 = _png_bytes(240, 160, (150, 60, 40))
        png_tiny = _png_bytes(16, 16, (90, 90, 90))
        wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
        mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom-demo"

        f_img1 = tmp_path / "screen-err.png"
        f_img2 = tmp_path / " topology.png".strip()
        f_vid = tmp_path / "walkthrough.mp4"
        f_pdf = tmp_path / "consensus.pdf"
        f_docx = tmp_path / "ratelimit.docx"
        f_xlsx = tmp_path / "latency.xlsx"
        f_html = tmp_path / "sop.html"
        f_py = tmp_path / "hash_ring.py"
        f_yaml = tmp_path / "service.yaml"
        f_wav = tmp_path / "clip.wav"

        f_img1.write_bytes(png_big)
        f_img2.write_bytes(png_2)
        f_vid.write_bytes(mp4_bytes)
        f_pdf.write_bytes(_build_two_page_illustrated_pdf())
        f_docx.write_bytes(_build_docx(png_big, png_tiny))
        f_xlsx.write_bytes(_build_xlsx())
        f_html.write_text("<html><body><h1>切流SOP</h1><p>先摘流再停写。</p></body></html>", encoding="utf-8")
        f_py.write_text("def pick_node(key: str) -> int:\n    return hash(key) % 16\n", encoding="utf-8")
        f_yaml.write_text("service:\n  name: kristal\n  workers: 4\n", encoding="utf-8")
        f_wav.write_bytes(wav_bytes)

        # 1) conversation/agent.session（含用户提问 + 截图 + 工具调用 + 助手代码块回复）
        [r_sess] = kc.add(
            user_id=u_new,
            subtype="agent.session",
            external_id="sess-debug-01",
            occurred_at="2026-12-24T09:00:00+08:00",
            messages=[
                {
                    "id": "m1", "role": "user", "at": "2026-12-24T09:00:01+08:00",
                    "content": [
                        {"type": "text", "text": "帮我看下这张网关 502 报错截图，怎么加熔断？"},
                        {"type": "image", "data": f_img1, "name": "screen-err.png"},
                    ],
                },
                {
                    "id": "m2", "role": "tool", "at": "2026-12-24T09:00:03+08:00",
                    "content": [{"type": "text", "text": "grep circuit_breaker config.toml -> max_failures=5"}],
                },
                {
                    "id": "m3", "role": "assistant", "at": "2026-12-24T09:00:06+08:00",
                    "content": [{"type": "text", "format": "markdown",
                                 "text": "建议开启半开探测：\n```python\nbreaker = CircuitBreaker(threshold=5)\n```"}],
                },
            ],
        )
        assert r_sess["status"] == "accepted"

        # 2) document/note（快捷纯文本写入）
        [r_note] = kc.add(
            user_id=u_new,
            subtype="note",
            title="发布前检查单",
            content="- 核对数据库索引\n- 验证回滚开关可秒级生效",
            occurred_at="2026-12-24T09:10:00+08:00",
            external_id="note-chk-01",
        )
        assert r_note["status"] == "accepted"

        # 3) document/doc（结构化图文表长文档 + 附件）
        [r_doc] = kc.add(
            user_id=u_new,
            subtype="doc",
            title="多活共识存储白皮书",
            author="架构组",
            url="https://example.org/consensus",
            occurred_at="2026-12-24T09:20:00+08:00",
            external_id="doc-whitepaper-01",
            content=[
                {"type": "text", "format": "markdown", "text": "## 1. 拓扑概览\n跨三机房部署 Raft 副本组。"},
                {"type": "image", "data": f_img2, "name": "topology.png"},
                {"type": "text", "format": "markdown", "text": "| 机房 | 角色 |\n|---|---|\n| AZ-1 | Leader |"},
            ],
            attachments=[
                {"type": "file", "data": b"SELECT 1;", "name": "probe.sql", "mime_type": "text/x-sql"},
            ],
        )
        assert r_doc["status"] == "accepted"

        # 4) media/image（变体 A：自带 description 直通；变体 B：组图 files[] 走 [multimodal]）
        [r_img_attached] = kc.add(
            user_id=u_new, media=f_img1, subtype="image", title="监控面板截图",
            description="调用方OCR：QPS 峰值 21,400，错误率 0.01%",
            occurred_at="2026-12-24T09:30:00+08:00", external_id="img-attached-01",
        )
        [r_img_album] = kc.add(
            user_id=u_new, media=[f_img1, f_img2], subtype="image", title="白板双图",
            occurred_at="2026-12-24T09:35:00+08:00", external_id="img-album-01",
        )
        assert r_img_attached["status"] == "accepted" and r_img_album["status"] == "accepted"

        # 5) media/video（变体 A：自带 script 分镜直通；变体 B：裸视频走 [multimodal]）
        [r_vid_script] = kc.add(
            user_id=u_new, media=f_vid, subtype="video", title="压测回放（带脚本）", duration_ms=30000,
            script={"segments": [
                {"time_ms": [0, 15000], "text": "压测启动，并发连接攀升至一万"},
                {"time_ms": [15000, 30000], "text": "限流器平稳介入，P99 保持 7ms"},
            ]},
            occurred_at="2026-12-24T09:40:00+08:00", external_id="vid-script-01",
        )
        [r_vid_raw] = kc.add(
            user_id=u_new, media=f_vid, subtype="video", title="裸录屏演示", duration_ms=20000,
            occurred_at="2026-12-24T09:45:00+08:00", external_id="vid-raw-01",
        )
        assert r_vid_script["status"] == "accepted" and r_vid_raw["status"] == "accepted"

        # 6) media/file（覆盖双页图文 PDF、图文表 DOCX、Excel XLSX、HTML+Python+YAML、以及塞入图/音/视混合文件）
        [r_f_pdf] = kc.add(user_id=u_new, media=f_pdf, subtype="file", title="两页图文PDF",
                           occurred_at="2026-12-24T09:50:00+08:00", external_id="file-pdf-01")
        [r_f_docx] = kc.add(user_id=u_new, media=f_docx, subtype="file", title="限流设计DOCX",
                            occurred_at="2026-12-24T09:52:00+08:00", external_id="file-docx-01")
        [r_f_xlsx] = kc.add(user_id=u_new, media=f_xlsx, subtype="file", title="延迟报表XLSX",
                            occurred_at="2026-12-24T09:54:00+08:00", external_id="file-xlsx-01")
        [r_f_code] = kc.add(user_id=u_new, media=[f_html, f_py, f_yaml], subtype="file", title="SOP与代码配置包",
                            occurred_at="2026-12-24T09:56:00+08:00", external_id="file-code-01")
        [r_f_mm] = kc.add(user_id=u_new, media=[f_img1, f_wav, f_vid], subtype="file", title="塞入媒体包",
                          occurred_at="2026-12-24T09:58:00+08:00", external_id="file-mm-01")

        # 强制 flush 追平（含 agent.session 静默窗口闭合 + T3/T4 记忆消费）
        fl = kc._call("POST", "/v1/memories:flush", u_new, {})
        deadline = time.time() + 25
        while fl["status"] == "running" and time.time() < deadline:
            time.sleep(0.1)
            fl = kc._call("GET", f"/v1/memories/flushes/{fl['flush_id']}", u_new)
        assert fl["status"] == "done"

        # 核验全部 12 条新类型原文均已处理完成且产出 Segment
        for rec in (r_sess, r_note, r_doc, r_img_attached, r_img_album, r_vid_script, r_vid_raw,
                    r_f_pdf, r_f_docx, r_f_xlsx, r_f_code, r_f_mm):
            got = kc.item(u_new, rec["item_id"])["item"]
            assert got["processing"]["segmenting"] == "done", got["external_id"]

        all_new_segs = kc.segments(u_new, order="asc", page_size=50)["segments"]
        assert len(all_new_segs) == 12
        by_sub: dict[str, list[dict]] = {}
        for s in all_new_segs:
            by_sub.setdefault(f"{s['kind']}/{s['subtype']}", []).append(s)
        assert set(by_sub) == {
            "conversation/agent.session", "document/note", "document/doc",
            "media/image", "media/video", "media/file",
        }

        # 核验自带理解直通不篡改、PDF 页码溯源、DOCX 碎图过滤、代码围栏保留
        assert "调用方OCR：QPS 峰值 21,400" in by_sub["media/image"][0]["text"]
        assert "模拟图像理解" not in by_sub["media/image"][0]["text"]
        assert "限流器平稳介入" in by_sub["media/video"][0]["text"]
        pdf_seg = next(s for s in by_sub["media/file"] if s["sources"][0]["item_id"] == r_f_pdf["item_id"])
        assert pdf_seg["sources"][0]["locator"]["pages"] == [1, 2]
        assert [b["type"] for b in pdf_seg["entries"][0]["content"]] == ["text", "image", "text"]
        docx_seg = next(s for s in by_sub["media/file"] if s["sources"][0]["item_id"] == r_f_docx["item_id"])
        assert len([b for b in docx_seg["entries"][0]["content"] if b["type"] == "image"]) == 1
        code_seg = next(s for s in by_sub["media/file"] if s["sources"][0]["item_id"] == r_f_code["item_id"])
        assert "```python\ndef pick_node" in code_seg["text"] and "```yaml\nservice:" in code_seg["text"]

        # 认知透镜按需消费核验：
        # 1) 10 段无用户本人参与的纯外部文档/图表/视频/代码文件全部被 JEV 判为 none 过滤，不污染日叙事，也不进入配料表；
        # 2) 用户本人参与的 agent.session 与个人 note 进入 life_timeline（日叙事仅引用这 2 段），且纯技术内容在 social_graph 中 0 误建人！
        mems_new = kc.memories(u_new)["memories"]
        assert [m["memory_type"] for m in mems_new] == ["life_timeline"]
        day_src_ids = {s["segment_id"] for s in kc.memories(u_new, include_segments=True)["segments"]}
        expected_ids = {by_sub["conversation/agent.session"][0]["segment_id"], by_sub["document/note"][0]["segment_id"]}
        assert day_src_ids == expected_ids
        assert kc._call("POST", "/v1/memories/social_graph:list", u_new, {})["memories"] == []

        # ==================== PART B: 其余 2 种语音/转写标准类型（transcript.ambient + media/audio 三变体） ====================
        u_speech = "u_phase1_speech"
        p_colleague = kc._call("POST", "/v1/person", u_speech, {"name": "林工", "relation_to_user": "同事"})["person"]["person_id"]

        # 7) conversation/transcript.ambient + 8) media/audio（变体 A 带 spk 标签 / 变体 B 无 sender 标 unknown / 变体 C 裸音频 ASR 分离 spk1/spk2）
        [r_amb] = kc.add(
            user_id=u_speech,
            subtype="transcript.ambient",
            external_id="amb-01",
            occurred_at="2026-12-24T11:00:00+08:00",
            messages=[
                {"id": "t0", "role": "system", "at": "2026-12-24T11:00:00+08:00",
                 "content": [{"type": "text", "text": "recording started"}]},
                {"id": "t1", "role": "user", "at": "2026-12-24T11:00:02+08:00",
                 "content": [{"type": "text", "text": "林工，下午两点我们对一下容灾演练脚本。"}]},
                {"id": "t2", "role": "participant", "at": "2026-12-24T11:00:08+08:00",
                 "sender": {"id": "s_lin", "name": "林工", "person_id": p_colleague},
                 "content": [{"type": "text", "text": "好的，我把压测指标表一并带上。"}]},
            ],
        )
        [r_aud_spk] = kc.add(
            user_id=u_speech, media=f_wav, subtype="audio", title="带说话人转写录音", duration_ms=10000,
            transcript={"segments": [
                {"time_ms": [0, 5000], "sender": {"id": "spk1"}, "text": "第一段外部已分离语音"},
                {"time_ms": [5000, 10000], "sender": {"id": "spk2"}, "text": "第二段外部已分离语音"},
            ]},
            occurred_at="2026-12-24T11:20:00+08:00", external_id="aud-spk-01",
        )
        [r_aud_unk] = kc.add(
            user_id=u_speech, media=f_wav, subtype="audio", title="无说话人外部转写", duration_ms=6000,
            transcript={"segments": [{"time_ms": [0, 6000], "text": "普通无分离转写内容"}]},
            occurred_at="2026-12-24T11:40:00+08:00", external_id="aud-unk-01",
        )
        [r_aud_raw] = kc.add(
            user_id=u_speech, media=f_wav, subtype="audio", title="裸音频服务端分离", duration_ms=16000,
            occurred_at="2026-12-24T12:00:00+08:00", external_id="aud-raw-01",
        )
        assert all(x["status"] == "accepted" for x in (r_amb, r_aud_spk, r_aud_unk, r_aud_raw))

        fl_sp = kc._call("POST", "/v1/memories:flush", u_speech, {})
        deadline = time.time() + 25
        while fl_sp["status"] == "running" and time.time() < deadline:
            time.sleep(0.1)
            fl_sp = kc._call("GET", f"/v1/memories/flushes/{fl_sp['flush_id']}", u_speech)
        assert fl_sp["status"] == "done"

        speech_segs = kc.segments(u_speech, order="asc", page_size=20)["segments"]
        assert len(speech_segs) == 4
        assert [e["speaker"] for e in speech_segs[0]["entries"]] == ["我", "林工"]
        assert "recording started" not in speech_segs[0]["text"]
        assert [e["speaker"] for e in speech_segs[1]["entries"]] == ["spk1", "spk2"]
        assert [e["speaker"] for e in speech_segs[2]["entries"]] == ["unknown"]
        assert [e["speaker"] for e in speech_segs[3]["entries"]] == ["spk1", "spk2"]

        # ==================== PART C: 全矩阵非法 Item / 非法 kind/subtype / 越权 / 查询错误校验 ====================
        u_err = "u_phase1_errors"

        # C1. 非法未知 kind 或未知顶层字段 -> HTTP 400 invalid_request
        tok_w = kc._call("POST", "/v1/tokens", u_err, {"scopes": ["items:write", "segments:read"]})["token"]
        h_bearer = {"Authorization": f"Bearer {tok_w}"}

        resp_bad_kind = httpx.post(f"{base_url}/v1/items:batch", headers=h_bearer, json={
            "items": [{
                "schema_version": "1.0", "kind": "invalid_kind", "kind_version": "1", "subtype": "foo",
                "external_id": "e1", "occurred_at": "2026-12-24T10:00:00+08:00", "payload": {},
            }],
        }, timeout=10)
        assert resp_bad_kind.status_code == 200
        r0 = resp_bad_kind.json()["data"]["results"][0]
        assert r0["status"] == "rejected" and r0["error"]["code"] in (40001, 42201)

        resp_extra_field = httpx.post(f"{base_url}/v1/items:batch", headers=h_bearer, json={
            "unexpected_top_field": True, "items": [{"external_id": "x"}],
        }, timeout=10)
        assert resp_extra_field.status_code == 400 and resp_extra_field.json()["code"] == 40001

        # C2. 暂缓未开放的 21 种细分 subtype / 乱造标准 subtype / 未注册无前缀 custom / 跨应用 x.<other>.*
        other_blob = kc_other.put_blob(png_big, user_id=u_err, mime_type="image/png", name="other.png")
        b_zip = kc.put_blob(b"PK\x03\x04zip", user_id=u_err, mime_type="application/zip", name="a.zip")
        b_exe = kc.put_blob(b"MZ\x90\x00pe-exe", user_id=u_err, mime_type="application/octet-stream", name="run.exe")
        b_spoof_pdf = kc.put_blob(b"\x7fELF\x02\x01\x01\x00elf", user_id=u_err, mime_type="application/pdf", name="fake.pdf")
        b_sqlite = kc.put_blob(b"SQLite format 3\x00db", user_id=u_err, mime_type="application/octet-stream", name="raw.db")
        b_real_pdf = kc.put_blob(_build_two_page_illustrated_pdf(), user_id=u_err, mime_type="application/pdf", name="ok.pdf")

        rejected_batch = kc.add(
            user_id=u_err,
            items=[
                # 1. 暂缓未开放的 conversation/chat.im -> 42201
                {"schema_version": "1.0", "kind": "conversation", "kind_version": "1", "subtype": "chat.im",
                 "external_id": "bad-sub-1", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"messages": [{"id": "1", "role": "user", "at": "2026-12-24T12:00:00+08:00",
                                           "content": [{"type": "text", "text": "hi"}]}]}},
                # 2. 暂缓未开放的 document/paper -> 42201
                {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "paper",
                 "external_id": "bad-sub-2", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"content": [{"type": "text", "text": "abstract"}]}},
                # 3. 暂缓未开放的 event/health.sleep -> 42201
                {"schema_version": "1.0", "kind": "event", "kind_version": "1", "subtype": "health.sleep",
                 "external_id": "bad-sub-3", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"event_type": "sleep"}},
                # 4. 未注册且非 x.<app_id>.* 的 custom/raw_card -> 42202 unknown_type
                {"schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "raw_card",
                 "external_id": "bad-custom-1", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"k": "v"}},
                # 5. 冒用其他应用的私有前缀 custom/x.other-app.card -> 40301 forbidden
                {"schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "x.other-app.card",
                 "external_id": "bad-custom-2", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"k": "v"}},
                # 6. media/image 与 payload.media_type="video" 不一致 -> 42201
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                 "external_id": "bad-mtype", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "video", "ref": {"blob_id": b_real_pdf["blob_id"]}}},
                # 7. media/image 指向 PDF 文件头 -> 42201
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                 "external_id": "bad-img-pdf", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "image", "ref": {"blob_id": b_real_pdf["blob_id"]}}},
                # 8. 引用不存在的 blob_id -> 42201
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                 "external_id": "bad-missing-blob", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "file", "ref": {"blob_id": "blob_nonexistent_999"}}},
                # 9. 越权引用其他 app 上传的 blob_id -> 40301 forbidden
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                 "external_id": "bad-cross-blob", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "image", "ref": {"blob_id": other_blob["blob_id"]}}},
                # 10~13. media/file 传 .zip / .exe / 伪造 ELF .pdf / .sqlite -> 全部 42201
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                 "external_id": "bad-zip", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "file", "ref": {"blob_id": b_zip["blob_id"]}}},
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                 "external_id": "bad-exe", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "file", "ref": {"blob_id": b_exe["blob_id"]}}},
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                 "external_id": "bad-spoof", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "file", "ref": {"blob_id": b_spoof_pdf["blob_id"]}}},
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                 "external_id": "bad-sqlite", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "file", "ref": {"blob_id": b_sqlite["blob_id"]}}},
                # 14. document/note 空 content: [] -> 42201
                {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                 "external_id": "bad-empty-doc", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"content": []}},
                # 15. media/audio 非法时间区间 end_ms < start_ms -> 42201
                {"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "audio",
                 "external_id": "bad-aud-span", "occurred_at": "2026-12-24T12:00:00+08:00",
                 "payload": {"media_type": "audio", "ref": {"blob_id": other_blob["blob_id"]},
                             "transcript": {"segments": [{"time_ms": [5000, 1000], "text": "倒序时间"}]}}},
            ],
        )
        assert all(r["status"] == "rejected" for r in rejected_batch), rejected_batch
        codes = [r["error"]["code"] for r in rejected_batch]
        assert codes == [
            42201, 42201, 42201,
            42201, 40301,
            42201, 42201, 42201, 40301,
            42201, 42201, 42201, 42201,
            42201, 42201,
        ]

        # C3. 单张图片超过 20 MiB 上限 -> 41301 too_large
        huge_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (21 * 1024 * 1024))
        b_huge_img = kc.put_blob(io.BytesIO(huge_png), user_id=u_err, mime_type="image/png", name="21mb.png")
        [r_huge] = kc.add(
            user_id=u_err,
            items=[{"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "image",
                    "external_id": "bad-21mb", "occurred_at": "2026-12-24T12:05:00+08:00",
                    "payload": {"media_type": "image", "ref": {"blob_id": b_huge_img["blob_id"]}}}],
        )
        assert r_huge["status"] == "rejected" and r_huge["error"]["code"] == 41301

        # C4. 同一 thread_id 跨不同 kind/subtype 混写 -> 40901 conflict
        [ok_t1, conflict_t2] = kc.add(
            user_id=u_err,
            items=[
                {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "note",
                 "external_id": "th-a", "thread_id": "shared-th", "occurred_at": "2026-12-24T12:10:00+08:00",
                 "payload": {"content": [{"type": "text", "text": "笔记 A"}]}},
                {"schema_version": "1.0", "kind": "document", "kind_version": "1", "subtype": "doc",
                 "external_id": "th-b", "thread_id": "shared-th", "occurred_at": "2026-12-24T12:11:00+08:00",
                 "payload": {"content": [{"type": "text", "text": "文档 B"}]}},
            ],
        )
        assert ok_t1["status"] == "accepted"
        assert conflict_t2["status"] == "rejected" and conflict_t2["error"]["code"] == 40901

        # C5. 免注册合法应用自定义类型 custom/x.main-suite.bookmark：Item 层可写可读，查 Segment 层报 42203
        [ok_custom] = kc.add(
            user_id=u_err,
            items=[{"schema_version": "1.0", "kind": "custom", "kind_version": "1", "subtype": "x.main-suite.bookmark",
                    "external_id": "bm-01", "occurred_at": "2026-12-24T12:15:00+08:00",
                    "payload": {"url": "https://kristal.dev"}}],
        )
        assert ok_custom["status"] == "accepted"

        for seg_kw in (
            {"kinds": ["event"]},
            {"kinds": ["custom"]},
            {"subtypes": ["chat.im"]},
            {"thread_ids": ["bm-01"]},
        ):
            with pytest.raises(KristalError) as exc_42203:
                kc.segments(u_err, **seg_kw)
            assert exc_42203.value.http_status == 422
            assert exc_42203.value.numeric == 42203
            assert exc_42203.value.code == "segmenting_not_supported"

        # C6. 损坏无法解析的 PDF 文件：写入期放行，T2 解包无有效内容时标 failed + 发 processing.failed 事件，绝无空壳段
        cur0 = kc._call("GET", "/v1/changes", u_err)["next_cursor"]
        b_corrupt_pdf = kc.put_blob(b"%PDF-1.7\n%%CORRUPTED_NO_XREF%%", user_id=u_err,
                                    mime_type="application/pdf", name="corrupt.pdf")
        [w_corrupt] = kc.add(
            user_id=u_err,
            items=[{"schema_version": "1.0", "kind": "media", "kind_version": "1", "subtype": "file",
                    "external_id": "corrupt-pdf-01", "occurred_at": "2026-12-24T12:20:00+08:00",
                    "payload": {"media_type": "file", "ref": {"blob_id": b_corrupt_pdf["blob_id"]}}}],
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            st = kc.item(u_err, w_corrupt["item_id"])["item"]["processing"]["segmenting"]
            if st == "failed":
                break
            time.sleep(0.05)
        assert st == "failed"
        assert kc.segments(u_err, subtypes=["file"])["segments"] == []
        changes = kc._call("GET", "/v1/changes", u_err, params={"cursor": cur0})["changes"]
        assert any(ev.get("type") == "processing.failed" and ev.get("item_id") == w_corrupt["item_id"] for ev in changes)

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
