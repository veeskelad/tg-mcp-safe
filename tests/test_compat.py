"""Схема инструментов совпадает со старым сервером (эталон tests/fixtures/tools.json)."""
import asyncio
import json
from pathlib import Path

import tg_mcp_safe.tools  # noqa: F401
from tg_mcp_safe.app import mcp

# Свои инструменты сверх эталона chigwell; всё остальное должно совпасть с эталоном.
EXTRA_TOOLS = {"create_upload", "send_post", "get_custom_emoji_set", "get_boosts_status", "set_chat_reactions", "get_media_content", "set_chat_username",
               "toggle_signatures", "toggle_content_protection", "set_discussion_group", "create_invite_link",
               "list_invite_links", "revoke_invite_link", "list_join_requests", "answer_join_request",
               "get_message_views", "get_channel_stats", "delete_channel",
               "get_stories_feed", "list_stories", "get_story_content", "download_story", "transcribe_voice"}

REF = {t["name"]: t for t in json.loads((Path(__file__).parent / "fixtures" / "tools.json").read_text())}


def _norm(schema):
    props = schema.get("properties", {})
    out = {}
    for k, v in props.items():
        types = sorted({x.get("type", "any") for x in v.get("anyOf", [v])})
        out[k] = (tuple(types), json.dumps(v.get("default", "<none>"), sort_keys=True))
    return out, sorted(schema.get("required", []))


def _ours():
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_same_names():
    ours = set(_ours())
    assert ours - EXTRA_TOOLS == set(REF), {"missing": sorted(set(REF) - ours), "extra": sorted(ours - set(REF) - EXTRA_TOOLS)}
    assert EXTRA_TOOLS <= ours


# Свои необязательные параметры поверх совместимых: старые вызовы работают как раньше.
EXTRA_PARAMS = {"send_file": {"reply_to", "base64", "filename", "upload_id", "as_document"}, "send_album": {"reply_to", "upload_ids"}}
# Стали необязательными (второй источник файла): старые вызовы их по-прежнему передают.
RELAXED_REQUIRED = {"send_file": {"file_path"}, "send_album": {"file_paths"}}


def test_same_params():
    ours = _ours()
    bad = {}
    for name, ref in REF.items():
        if name not in ours:
            continue
        (props, req), b = _norm(ours[name].inputSchema), _norm(ref["inputSchema"])
        extra = EXTRA_PARAMS.get(name, set())
        props = {k: v for k, v in props.items() if k not in extra}
        relaxed = RELAXED_REQUIRED.get(name, set())
        ref_props = {k: v for k, v in b[0].items() if k not in relaxed}
        props = {k: v for k, v in props.items() if k not in relaxed}
        assert extra.isdisjoint(req), (name, "новый параметр не должен быть обязательным")
        a, b = (props, sorted(set(req) | (relaxed & set(b[1])))), (ref_props, b[1])
        if a != b:
            bad[name] = {"ours": a, "ref": b}
    assert not bad, json.dumps(bad, ensure_ascii=False, indent=1)


def test_same_readonly():
    ours = _ours()
    bad = [n for n, r in REF.items() if n in ours and bool((r["annotations"] or {}).get("readOnlyHint")) != bool(ours[n].annotations.readOnlyHint)]
    assert not bad, bad
