"""将原图和标注图嵌入报告，并写入正式结果。"""

import base64
import html
import io
import json
from pathlib import Path


def jpeg_url(image):
    """把内存中的卷面图按现行报告质量编码成可内嵌资源。"""
    with io.BytesIO() as buffer:
        image.save(buffer, "JPEG", quality=95)
        return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def render_embedded(data, images, title):
    """按原图索引内嵌原图与标注图。"""
    data["heading"] = title
    template = (Path(__file__).resolve().parents[1] / "report.input-images.template.html").read_text(encoding="utf-8")
    figures = []
    for i, (page, (original, encoded)) in enumerate(zip(data["input_images"], images, strict=True), 1):
        name = page["name"]
        page["original_url"] = original
        figures.append(f'<figure style="margin:14px 0"><figcaption>图 {i} · {html.escape(name)}</figcaption>'
                       f'<img id="annotated-{i}" loading="lazy" style="width:100%;display:block" '
                       f'alt="{html.escape(name)}" src="{encoded}"></figure>')
    content = template.replace("/*PAYLOAD*/null", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
    content = content.replace("ids.original.src='images/'+page.name+'.jpg';", "ids.original.src=page.original_url;")
    content = content.replace("ids.download.href='images/'+page.name+'_annotated.jpg';",
                              "ids.download.href=document.getElementById('annotated-'+(Number(ids.page.value)+1)).src;"
                              "ids.download.download=page.name+'_annotated.jpg';ids.download.textContent='下载标注图';")
    content = content.replace("</main>", "<section><details><summary>直接查看所有标注图</summary>"
                              + "".join(figures) + "</details></section></main>", 1)
    if "images/'+page.name" in content or content.count("data:image/jpeg;base64,") != 2 * len(figures):
        raise ValueError("报告模板资源引用未全部内嵌")
    return content


def write_pair(output, content, result, json_output):
    """创建报告和同名结果，任一输出冲突时保留已有文件。"""
    document = json.dumps(result, ensure_ascii=False, indent=2)
    created = []
    try:
        for path, text in ((output, content), (json_output, document)):
            with path.open("x", encoding="utf-8") as stream:
                created.append(path)
                stream.write(text)
    except OSError:
        for path in created:
            path.unlink()
        raise
