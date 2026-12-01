"""Prepare tag-free reviewer materials while binding replies to the full corpus digest."""
from __future__ import annotations

import argparse
from html import escape
from pathlib import Path

from core.patcher import apply_patch
from core.schema import Level
from eval.benchmark_v2.annotation import ReviewCorpus, parse_document, sha, write_new


REVIEW_STYLE = """
:root{color-scheme:light;--ink:#172c29;--muted:#4f615b;--line:#c4d4c8;--paper:#fffefa;--accent:#185e53}
*{box-sizing:border-box}body{margin:0;background:#eaf0e9;color:var(--ink);
font:16px/1.55 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
main{max-width:1150px;margin:auto;padding:24px}
h1{font-size:clamp(1.5rem,5vw,2.2rem);margin:0}p{margin:.55em 0}
.intro{margin:0 0 1.35rem}.digest{overflow-wrap:anywhere;color:var(--muted);font-size:.86rem}
a{color:var(--accent)}.references{display:flex;gap:1rem;flex-wrap:wrap}
.task{background:var(--paper);border:1px solid var(--line);border-radius:10px;margin:.6rem 0}
summary{cursor:pointer;font-weight:700;padding:.75rem 1rem}
.content{padding:0 1rem 1rem}.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
figure{margin:0;min-width:0}figcaption{font-weight:700}.rules{color:var(--muted);font-size:.85rem}
.scroller{overflow:auto;max-width:100%}.map{border-collapse:collapse;font:14px/1.1 monospace}
.map td,.map th{min-width:25px;height:25px;padding:4px;text-align:center;border:1px solid #cfdbd0}
.map th{font-weight:400;background:#f1f5ed}.wall{background:#263d39;color:#fff}
.water{background:#e1ede9}.occupied{background:#dbece3;font-weight:700}
.changed{box-shadow:inset 0 0 0 2px #9a561c;font-weight:800}
mark{background:#f8dfb3;color:#5b310e;padding:.08em .3em;border-radius:3px}
.zone-list{font-size:.85rem;overflow-wrap:anywhere}.terrain{color:var(--muted);font-size:.85rem}
@media(max-width:720px){main{padding:16px}.pair{grid-template-columns:minmax(0,1fr)}}
"""

TERRAIN_GLYPHS = {"floor": ".", "wall": "#", "bridge": "=", "swamp": "~"}
ARROWS = {"N": "^", "S": "v", "W": "<", "E": ">"}
ENTITY_GLYPHS = {"door": "D", "key": "K", "energy_pack": "+"}


def level_cells(level: Level) -> dict:
    tiles = {(item.x, item.y): item for item in level.tiles}
    objects = {(item.x, item.y): item for item in level.entities}
    cells = {}
    for y in range(level.height):
        for x in range(level.width):
            coord = (x, y)
            tile, entity = tiles.get(coord), objects.get(coord)
            terrain = tile.type if tile else "floor"
            direction = tile.allow_dir if tile else None
            glyph = ARROWS[direction] if terrain == "one_way" else TERRAIN_GLYPHS.get(terrain, ".")
            descriptions = [f"({x},{y}) {terrain}"]
            flag = "wall" if terrain == "wall" else "water" if terrain in {"bridge", "swamp"} else ""
            if direction:
                descriptions.append(f"允许进入方向 {direction}")
            if tile and tile.move_cost is not None:
                descriptions.append(f"地块耗能 {tile.move_cost}")
            if entity:
                glyph, flag = ENTITY_GLYPHS[entity.type], "occupied"
                properties = [entity.id, entity.type]
                if entity.key_id:
                    properties.append(f"钥匙组 {entity.key_id}")
                if entity.amount is not None:
                    properties.append(f"补给 {entity.amount}")
                descriptions.append(" ".join(properties))
            if coord in (level.rules.start, level.rules.goal):
                glyph = "S" if coord == level.rules.start else "G"
                flag = "occupied"
                descriptions.append("起点" if glyph == "S" else "终点")
            cells[coord] = glyph, " · ".join(descriptions), flag
    return cells


def html_map(level: Level, peer: Level, cells: dict, caption: str, changed: set) -> str:
    cols = "".join(f'<th scope="col">{x}</th>' for x in range(level.width))
    rows = []
    for y in range(level.height):
        columns = []
        for x in range(level.width):
            glyph, description, flag = cells[x, y]
            css = flag + (" changed" if (x, y) in changed else "")
            columns.append(f'<td class="{css.strip()}" title="{escape(description)}" aria-label="{escape(description)}">'
                           f'{escape(glyph)}</td>')
        rows.append(f'<tr><th scope="row">{y}</th>{"".join(columns)}</tr>')
    values = []
    for name, label in (("initial_energy", "起始能量"), ("max_energy", "能量上限"),
                        ("max_steps", "步数上限"), ("base_move_cost", "基础耗能")):
        value = getattr(level.rules, name)
        field = f"{label} {value}"
        values.append(f"<mark>{field}</mark>" if value != getattr(peer.rules, name) else field)
    zones = " · ".join(f"{name} " + "、".join(f"({x},{y})" for x, y in coordinates)
                       for name, coordinates in sorted(level.zones.items()))
    return (f'<figure><figcaption>{caption}</figcaption>'
            f'<p class="rules">{" · ".join(values)}</p>'
            f'<div class="scroller"><table class="map" aria-label="{caption}">'
            f'<thead><tr><th scope="col">y\\x</th>{cols}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            f'<p class="zone-list">{escape(zones)}</p></figure>')


def render_review_task(task, base: Level, level: Level, *, initially_open: bool) -> str:
    before, after = level_cells(base), level_cells(level)
    changed = {coord for coord in after if before[coord] != after[coord]}
    attr = " open" if initially_open else ""
    return (f'<details class="task"{attr}><summary>{escape(task.task_id)}</summary><div class="content">'
            f'<p>{escape(task.intent)}</p><p class="rules">搜索节点上限 {task.max_nodes}</p><div class="pair">'
            f'{html_map(base, level, before, "改动前", changed)}{html_map(level, base, after, "改动后", changed)}</div></div></details>')


def review_html(checksum: str, sections: list[str]) -> str:
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LevelProof 独立标注</title><style>{REVIEW_STYLE}</style></head>
<body><main><div class="intro"><h1>LevelProof 独立标注</h1>
<p class="digest">题库 SHA-256 {checksum}</p>
<p class="references"><a href="inputs.json">查看完整关卡与改动</a><a href="labels.template.json" download>下载标注模板</a></p>
<p class="terrain">描边标记改动格，高亮标记规则数值变化。悬停可看坐标与地块属性。# 墙，S 起点，G 终点，K 钥匙，D 门，+ 补给，箭头为允许进入方向。</p>
</div>{"".join(sections)}</main></body></html>
"""


def render_map(level: Level) -> str:
    cells = level_cells(level)
    canvas = [[cells[x, y][0] for x in range(level.width)] for y in range(level.height)]
    return "\n".join(["    " + " ".join(str(i % 10) for i in range(level.width)),
                       *(f"{y:02}  {' '.join(line)}" for y, line in enumerate(canvas))])


def export_packet(corpus_path: Path, destination: Path) -> None:
    payload = corpus_path.read_bytes()
    corpus = parse_document(payload, ReviewCorpus)
    checksum = sha(payload)
    fence = chr(96) * 3
    pages = ["# LevelProof 独立标注材料", "", f"试题包 SHA-256 {checksum}", "",
             "每题按改动独立判断。精确坐标、门钥匙关系、移动耗能和验证节点预算见 inputs.json。",
             "图例 # 墙，S 起点，G 终点，K 钥匙，D 门，+ 补给，箭头表示允许进入方向。", ""]
    tasks = []
    sections = []
    for task in corpus.tasks:
        base = corpus.levels[task.map_id]
        level, _ = apply_patch(base, task.mutation)
        sections.append(render_review_task(task, base, level, initially_open=not sections))
        pages.extend([f"## {task.task_id}", "", task.intent, "", fence + "text", render_map(level), fence, ""])
        reviewer_task = task.model_dump(mode="json", exclude={"tags": True})
        reviewer_task["mutation"]["rationale"] = "Controlled level change"
        tasks.append(reviewer_task)
    destination.mkdir(parents=True, exist_ok=False)
    write_new(destination / "inputs.json", {"corpus_sha256": checksum, "levels": {
        key: level.model_dump(mode="json") for key, level in corpus.levels.items()
    }, "tasks": tasks})
    write_new(destination / "labels.template.json", {
        "participant_id": "", "corpus_sha256": checksum, "labels": {
            task.task_id: {"expected_verdict": None, "predicates": [], "reasoning": ""} for task in corpus.tasks
        },
    })
    (destination / "index.html").write_text(review_html(checksum, sections), encoding="utf-8", newline="\n")
    (destination / "maps.md").write_text("\n".join(pages), encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    export_packet(args.corpus, args.out)


if __name__ == "__main__":
    main()

