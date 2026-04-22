from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional
import json, uuid, os
from supabase import create_client

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
sb = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL else None

# ── 모델 ──────────────────────────────────────────────

class TreeCreate(BaseModel):
    title: str
    platform: str = "manual"

class ShotCreate(BaseModel):
    tree_id: str
    parent_id: Optional[str] = None
    branch: str = "A"
    seq: int
    user_content: str
    asst_content: str

class KnotToggle(BaseModel):
    is_knot: bool

class LeafToggle(BaseModel):
    is_active: bool

class TrunkToggle(BaseModel):
    is_selected: bool

# ── Tree ──────────────────────────────────────────────

@app.get("/trees")
def get_trees():
    res = sb.table("trees").select("*").order("created_at", desc=True).execute()
    return res.data

@app.post("/trees")
def create_tree(body: TreeCreate):
    tree_id = f"tree_{uuid.uuid4().hex[:8]}"
    res = sb.table("trees").insert({
        "id": tree_id,
        "title": body.title,
        "platform": body.platform
    }).execute()
    return res.data[0]

@app.delete("/trees/{tree_id}")
def delete_tree(tree_id: str):
    sb.table("trees").delete().eq("id", tree_id).execute()
    return {"ok": True}

# ── Shot ──────────────────────────────────────────────

@app.get("/trees/{tree_id}/shots")
def get_shots(tree_id: str):
    res = sb.table("shots").select("*").eq("tree_id", tree_id).order("seq").execute()
    return res.data

@app.post("/shots")
def create_shot(body: ShotCreate):
    # ID 생성: 부모 없으면 A1, 있으면 A7_B1 형태
    if body.parent_id is None:
        shot_id = f"{body.branch}{body.seq}"
    else:
        shot_id = f"{body.parent_id}_{body.branch}{body.seq}"

    res = sb.table("shots").insert({
        "id": shot_id,
        "tree_id": body.tree_id,
        "parent_id": body.parent_id,
        "branch": body.branch,
        "seq": body.seq,
        "user_content": body.user_content,
        "asst_content": body.asst_content,
    }).execute()
    return res.data[0]

@app.patch("/shots/{shot_id}/knot")
def toggle_knot(shot_id: str, body: KnotToggle):
    sb.table("shots").update({"is_knot": body.is_knot}).eq("id", shot_id).execute()
    return {"ok": True}

@app.patch("/shots/{shot_id}/leaf")
def toggle_leaf(shot_id: str, body: LeafToggle):
    sb.table("shots").update({"is_active": body.is_active}).eq("id", shot_id).execute()
    return {"ok": True}

@app.delete("/shots/{shot_id}")
def delete_shot(shot_id: str):
    # 하위 Shot들 재귀 삭제 (parent_id 기준)
    def delete_recursive(sid):
        children = sb.table("shots").select("id").eq("parent_id", sid).execute().data
        for c in children:
            delete_recursive(c["id"])
        sb.table("shots").delete().eq("id", sid).execute()
    delete_recursive(shot_id)
    return {"ok": True}

# ── Trunk ──────────────────────────────────────────────

@app.get("/trees/{tree_id}/trunks")
def get_trunks(tree_id: str):
    res = sb.table("trunks").select("*").eq("tree_id", tree_id).execute()
    return res.data

@app.patch("/trunks/{trunk_id}/select")
def toggle_trunk(trunk_id: str, body: TrunkToggle):
    sb.table("trunks").update({"is_selected": body.is_selected}).eq("id", trunk_id).execute()
    return {"ok": True}

# ── Import (파서) ──────────────────────────────────────

@app.post("/import")
async def import_chat(file: UploadFile = File(...), tree_id: str = "", title: str = ""):
    content = await file.read()
    filename = file.filename or ""

    try:
        data = json.loads(content)
    except:
        raise HTTPException(400, "JSON 파싱 실패")

    # 새 Tree 생성 (tree_id 없으면)
    if not tree_id:
        tree_id = f"tree_{uuid.uuid4().hex[:8]}"
        sb.table("trees").insert({
            "id": tree_id,
            "title": title or filename,
            "platform": detect_platform(data)
        }).execute()

    # 플랫폼별 파싱
    shots = parse_shots(data)

    # Shot 저장 (선형 체인: parent_id 순차 연결)
    prev_id = None
    for i, shot in enumerate(shots):
        shot_id = f"{tree_id}_A{i+1}"
        sb.table("shots").insert({
            "id": shot_id,
            "tree_id": tree_id,
            "parent_id": prev_id,
            "branch": "A",
            "seq": i + 1,
            "user_content": shot["user"],
            "asst_content": shot["assistant"],
        }).execute()
        prev_id = shot_id

    # Trunk 자동 생성 (선형이므로 A1~마지막)
    if shots:
        trunk_id = f"trunk_{uuid.uuid4().hex[:8]}"
        sb.table("trunks").insert({
            "id": trunk_id,
            "tree_id": tree_id,
            "start_shot_id": "A1",
            "end_shot_id": f"A{len(shots)}",
        }).execute()

    return {"tree_id": tree_id, "shot_count": len(shots)}


def detect_platform(data):
    if isinstance(data, list) and data and "mapping" in data[0]:
        return "chatgpt"
    if isinstance(data, dict) and "conversations" in data:
        return "claude"
    return "manual"


def parse_shots(data):
    shots = []

    # Claude export 형식
    if isinstance(data, dict) and "conversations" in data:
        for conv in data["conversations"]:
            messages = conv.get("messages", [])
            pairs = pair_messages(messages, "human", "assistant")
            shots.extend(pairs)

    # ChatGPT export 형식
    elif isinstance(data, list) and data and "mapping" in data[0]:
        for conv in data:
            mapping = conv.get("mapping", {})
            messages = extract_chatgpt_messages(mapping)
            pairs = pair_messages(messages, "user", "assistant")
            shots.extend(pairs)

    # 단일 대화 형식
    elif isinstance(data, dict) and "messages" in data:
        messages = data["messages"]
        pairs = pair_messages(messages, "user", "assistant")
        shots.extend(pairs)

    return shots


def pair_messages(messages, user_role, asst_role):
    pairs = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role") or msg.get("author", {}).get("role", "")
        content = extract_content(msg)
        if role == user_role and i + 1 < len(messages):
            next_msg = messages[i + 1]
            next_role = next_msg.get("role") or next_msg.get("author", {}).get("role", "")
            next_content = extract_content(next_msg)
            if next_role == asst_role:
                pairs.append({"user": content, "assistant": next_content})
                i += 2
                continue
        i += 1
    return pairs


def extract_content(msg):
    content = msg.get("content", "")
    if isinstance(content, list):
        return " ".join(
            c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
        )
    return str(content)


def extract_chatgpt_messages(mapping):
    messages = []
    for node in mapping.values():
        msg = node.get("message")
        if msg and msg.get("content"):
            messages.append(msg)
    messages.sort(key=lambda m: m.get("create_time") or 0)
    return messages


# ── Export ────────────────────────────────────────────

@app.get("/export/{tree_id}")
def export_trunk(tree_id: str, format: str = "markdown"):
    # 선택된 Trunk의 Shot들 추출
    trunks = sb.table("trunks").select("*").eq("tree_id", tree_id).eq("is_selected", True).execute().data
    if not trunks:
        raise HTTPException(404, "선택된 Trunk 없음")

    all_shots = []
    for trunk in trunks:
        shots = sb.table("shots").select("*").eq("tree_id", tree_id).order("seq").execute().data
        # start~end 구간만 필터
        collecting = False
        for shot in shots:
            if shot["id"] == trunk["start_shot_id"]:
                collecting = True
            if collecting:
                all_shots.append(shot)
            if shot["id"] == trunk["end_shot_id"]:
                collecting = False

    if format == "json":
        return {"shots": all_shots}

    # Markdown 변환
    md = "# Exported Chat\n\n"
    for shot in all_shots:
        md += f"**User**\n{shot['user_content']}\n\n"
        md += f"**Assistant**\n{shot['asst_content']}\n\n---\n\n"

    return {"markdown": md, "shot_count": len(all_shots)}


@app.get("/health")
def health():
    return {"ok": True}
