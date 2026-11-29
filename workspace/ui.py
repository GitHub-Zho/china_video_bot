"""Gradio view for the local, review-first project workspace."""

from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path
from urllib.parse import quote

import gradio as gr

from timeline.prepared import DEFAULT_MAX_PREPARED_VIDEO_BYTES


WORKSPACE_CSS = Path(__file__).with_name("styles.css")
_STAGES = {
    "source": ("01", "素材", "检查来源与准备好的 MP4。"),
    "transcribe_source": ("02", "转录", "查看带时间戳的原始话语。"),
    "analyze_source": ("03", "内容理解", "校对整体摘要和画面片段。"),
    "director_control": ("04", "导演设定", "定义创作目标、形式、时长和语言。"),
    "plan_source": ("05", "剪辑计划", "查看场景顺序、旁白和对应的素材证据。"),
    "build_timeline": ("06", "时间线", "检查切点和输出时长。当前仅支持原素材片段。"),
    "render_preview": ("07", "预览", "原素材静音粗剪，未加旁白、字幕或音乐。"),
}
_RUN_LABELS = {
    "transcribe_source": "运行转录",
    "analyze_source": "运行分析",
    "plan_source": "生成剪辑计划",
    "build_timeline": "构建时间线",
    "render_preview": "渲染预览",
}
_DIRECTOR_MAIN = {"creative_goal", "format_preset", "target_duration_sec", "narration_language"}
_SCENE_STAGES = {"analyze_source", "plan_source"}
_READ_FAILURES = (ValueError, RuntimeError, LookupError, OSError)
_STATUS_TEXT = {
    "Archived project (read-only).": "已归档（只读）。",
    "This workflow does not use prepared video.": "此工作流无需准备 MP4。",
    "Prepared video selected.": "已选择准备好的 MP4。",
    "No eligible prepared video is selected.": "未选择可用的 MP4。",
    "Import or select prepared video for the registered source.": "为登记的来源导入或选择一个 MP4。",
    "Director Control selected.": "已选择导演设定。",
    "Save and select a Director Control version.": "先保存一个导演设定，再将它设为活动版本。",
    "Current Preview is not eligible for playback.": "当前预览不能播放。",
    "Active revision is stale or invalid.": "活动版本已过期或不可用。",
    "Active revision needs approval.": "活动版本待批准。",
    "Active revision is ready.": "活动版本就绪。",
    "Ready to run.": "可以运行。",
    "No Active revision.": "无活动版本。",
    "Approved.": "已批准。",
    "Running.": "正在运行。",
    "Queued.": "正在排队。",
    "Latest attempt: succeeded.": "上次运行成功。",
    "Latest attempt: failed.": "上次运行失败。",
    "Latest attempt: canceled.": "上次运行已取消。",
    "Stage run unavailable in this workspace.": "此工作区未启用该阶段。",
    "Stage run unavailable: no execution capability is configured.": "未配置该阶段所需的执行能力。",
    "Timeline v1 supports only source scenes; this Edit Plan includes stock or generated media.":
        "时间线 v1 仅支持原素材；此计划含素材库画面或生成画面。",
    "Select a valid Transcript for the project's exact source.": "为当前项目的来源选择有效转录。",
    "Select and approve a valid Edit Plan.": "选择并批准有效的剪辑计划。",
    "Waiting for ": "等待：",
    "the current attempt to finish": "当前运行结束",
    "a fresh Active Transcript": "有效的活动转录",
    "fresh, approved Understanding": "有效且已批准的内容理解",
    "a fresh, approved Edit Plan": "有效且已批准的剪辑计划",
    "a fresh, approved Timeline": "有效且已批准的时间线",
    "selected prepared video": "选中的 MP4",
    "selected Director Control": "选中的导演设定",
    "selected Transcript": "选中的转录",
    "selected Understanding": "选中的内容理解",
    "selected Edit Plan": "选中的剪辑计划",
    "selected Timeline": "选中的时间线",
    "an active project": "可编辑的项目",
    "valid inputs": "有效的上游输入",
}


def _preview_markup(store: str, project: str, view: dict) -> str:
    preview = view.get("preview_id")
    if not preview or preview != view.get("selected") or preview != view.get("active"):
        return ""
    url = "/media/" + "/".join(quote(part, safe="") for part in (store, project, preview))
    return (
        '<video class="workspace-video" controls playsinline preload="metadata" '
        f'aria-label="原素材静音粗剪" src="{escape(url, quote=True)}"></video>'
    )


def _stage_pairs(service, project):
    return [
        (f"{_STAGES[stage][0]}  {_STAGES[stage][1]}", stage)
        for _, stage in service.stages(project)
        if stage in _STAGES
    ]


def _status_text(text: str) -> str:
    for original, localized in _STATUS_TEXT.items():
        text = text.replace(original, localized)
    return text.replace("。 ", "。").replace(", ", "、").removesuffix(".") + ("。" if text.endswith(".") else "")


def _time(sec: float) -> str:
    minutes, seconds = divmod(round(sec * 1000), 60_000)
    return f"{minutes:02d}:{seconds / 1000:06.3f}"


def _stage_text(stage: str, payload: dict) -> str:
    if not payload:
        return "暂无可查看的版本。"
    if stage == "source":
        parts = []
        if payload.get("source_name"):
            parts.append(str(payload["source_name"]))
        if payload.get("source_uri"):
            parts.append(f"已登记的来源\n{payload['source_uri']}")
        prepared = payload.get("prepared")
        if prepared:
            duration = prepared.get("duration_us") if isinstance(prepared, dict) else None
            parts.append("已准备 MP4" + (f" · {_time(duration / 1_000_000)}" if duration else ""))
        elif not parts:
            parts.append("尚未选择可查看的素材版本。")
        else:
            parts.append("未准备可用于预览的 MP4。")
        return "\n\n".join(parts)
    if stage == "transcribe_source":
        return "\n\n".join(
            f"{_time(span['start_sec'])} – {_time(span['end_sec'])}\n{span['text']}"
            for span in payload.get("spans", [])
        ) or "该版本未检测到话语。"
    if stage == "analyze_source":
        sections = [payload.get("global_summary", "")]
        for i, segment in enumerate(payload.get("segments", []), 1):
            sections.append(
                f"片段 {i:02d}  ·  {_time(segment['start_sec'])} – {_time(segment['end_sec'])}\n"
                f"{segment['semantic_summary']}\n画面：{segment['visual_description']}"
            )
        return "\n\n".join(sections)
    if stage == "director_control":
        return str(payload.get("creative_goal", ""))
    if stage == "plan_source":
        lines = []
        known_evidence = payload.get("source_evidence", {})
        for i, scene in enumerate(payload.get("scenes", []), 1):
            sources = scene.get("source_segment_ids", [])
            evidence = []
            for ident in sources:
                segment = known_evidence.get(ident)
                if segment:
                    evidence.append(
                        f"{_time(segment['start_sec'])} – {_time(segment['end_sec'])} · {segment['semantic_summary']}"
                    )
            evidence_text = "\n".join(evidence) or (f"{len(sources)} 个来源片段（ID 见技术详情）" if sources else "无")
            media = {"source": "原素材", "stock": "素材库", "generated": "生成画面"}.get(scene["media_strategy"], scene["media_strategy"])
            lines.append(
                f"场景 {i:02d}  ·  {scene['target_duration_sec']:g} 秒  ·  {media}\n"
                f"{scene['visual_intent']}\n旁白：{scene.get('narration') or '无'}\n"
                f"素材证据：{evidence_text}"
            )
        return "\n\n".join(lines)
    if stage == "build_timeline":
        fps = payload.get("frames_per_second", 25)
        clips = payload.get("clips", [])
        duration = sum(clip["frame_count"] for clip in clips) / fps
        lines = [f"{len(clips)} 个切段  ·  {_time(duration)}  ·  {fps} fps"]
        for i, clip in enumerate(clips, 1):
            start = clip["start_frame"] / fps
            end = start + clip["frame_count"] / fps
            lines.append(
                f"切段 {i:02d}  ·  输出 {_time(start)} – {_time(end)}\n"
                f"素材 {_time(clip['source_in_us'] / 1_000_000)} – {_time(clip['source_out_us'] / 1_000_000)}"
            )
        return "\n\n".join(lines)
    return "已保存预览版本。只有当前有效的活动版本可以播放。"


def _revision_choices(revisions: list[tuple[str, str]]) -> list[tuple[str, str]]:
    choices = []
    labels = set()
    for i, (label, ident) in enumerate(revisions, 1):
        version, separator, details = label.partition(" · ")
        if version.startswith("Version "):
            version = version.replace("Version ", "版本 ", 1)
        if separator:
            producer = details.partition(" · ")[0]
            version += f" · {dict(human='人工', executor='运行', system='系统').get(producer, producer)}"
        if version in labels:
            version += f"（列表第 {i} 项）"
        labels.add(version)
        choices.append((version, ident))
    return choices


def _edit_items(stage: str, payload: dict) -> dict:
    key, id_key = ("segments", "segment_id") if stage == "analyze_source" else ("scenes", "scene_id")
    return {item[id_key]: item for item in payload.get(key, [])}


def _item_fields(stage: str, item: dict) -> tuple[str, str]:
    keys = ("semantic_summary", "visual_description") if stage == "analyze_source" else ("narration", "visual_intent")
    return item.get(keys[0]) or "", item.get(keys[1]) or ""


def _action_error(exc: Exception) -> str:
    # Domain validation is actionable. Never echo paths or raw infrastructure errors.
    if isinstance(exc, (ValueError, RuntimeError)):
        detail = str(exc).strip()
        if (
            detail and len(detail) <= 280 and "\n" not in detail
            and not re.search(r"[/\\]|://|token|credential|secret|api.key", detail, re.IGNORECASE)
        ):
            return f"未完成 · {detail}"
    return "未完成 · 请刷新状态、确认当前项目和版本后重试。"


def _director_values(goal, preset, duration, language, advanced) -> dict:
    try:
        extra = json.loads(advanced or "{}")
    except ValueError as exc:
        raise ValueError("高级字段需要有效的 JSON 对象。") from exc
    if not isinstance(extra, dict) or _DIRECTOR_MAIN.intersection(extra) or "schema_version" in extra:
        raise ValueError("高级字段需要 JSON 对象，且不能覆盖上方的基本字段。")
    return dict(extra, creative_goal=goal, format_preset=preset, target_duration_sec=duration, narration_language=language)


def build_workspace(stores) -> gr.Blocks:
    """Build UI event bindings without starting a server or performing work."""
    then = dict(api_visibility="private", concurrency_id="workspace-ui", concurrency_limit=1, show_progress="hidden")

    with gr.Blocks(title="项目工作台 · China Video Bot", analytics_enabled=False, fill_width=True) as app:
        memory = gr.BrowserState(default_value={})
        edit_data = gr.State({})
        with gr.Column(elem_id="workspace-shell"):
            gr.HTML(
                '<header class="workspace-masthead">'
                '<div><div class="workspace-kicker">CHINA VIDEO BOT / EDITOR</div><h1>项目工作台</h1></div>'
                '<div class="workspace-local"><span aria-hidden="true"></span>本地审阅</div></header>'
            )
            with gr.Row(elem_id="workspace-toolbar"):
                store = gr.Dropdown(
                    [("合成演示", "demo"), ("实际项目", "projects")],
                    value="demo", label="工作区", filterable=False, scale=1, min_width=130,
                )
                project = gr.Dropdown(choices=[], value=None, label="打开项目", scale=3, min_width=150)
                refresh = gr.Button("刷新状态", size="sm", scale=0, min_width=110)
                demo_title = gr.Textbox(placeholder="例如：静音粗剪练习", label="新演示名称", scale=2, min_width=140, max_length=120)
                create = gr.Button("创建演示", size="sm", scale=0, min_width=110)
            banner = gr.Textbox(
                "合成演示使用独立存储和合成素材，不调用外部模型。", label="工作区提示", show_label=False,
                interactive=False, container=False, elem_classes=["workspace-plaintext", "workspace-banner"],
            )
            notice = gr.Textbox(label="操作反馈", show_label=False, interactive=False, container=False,
                                visible=False, elem_classes=["workspace-plaintext", "workspace-notice"])
            empty = gr.Markdown(
                "## 先打开一个项目\n从列表重新打开演示或实际项目，或创建一个新的合成演示。",
                elem_id="workspace-empty",
            )
            with gr.Row(visible=False, elem_id="workspace-body") as body:
                with gr.Column(scale=1, min_width=0, elem_classes="workspace-panel"):
                    gr.Markdown("### 剪辑阶段")
                    stage = gr.Radio(choices=[], value=None, label="剪辑阶段", show_label=False, elem_id="workspace-stages")
                with gr.Column(scale=3, min_width=0, elem_classes=["workspace-panel", "workspace-review"]):
                    heading = gr.Markdown()
                    status = gr.Textbox(
                        label="阶段状态", lines=2, max_lines=4, interactive=False,
                        elem_classes="workspace-status",
                    )
                    player = gr.HTML(value="", visible=False, elem_id="workspace-player", js_on_load=None)
                    content = gr.Textbox(label="审阅内容", interactive=False, lines=3, max_lines=14, elem_classes="workspace-readout")
                    with gr.Group(visible=False, elem_classes="workspace-form") as dir_form:
                        goal = gr.Textbox(label="创作目标", placeholder="这段视频想说明什么？", lines=2)
                        with gr.Row():
                            preset = gr.Dropdown([("知识分享 (info)", "info"), ("传播增长 (growth)", "growth")],
                                                 value="info", label="形式", filterable=False, min_width=114)
                            duration = gr.Number(value=None, label="目标时长（秒）", minimum=0.001, step=0.1, min_width=120)
                            language = gr.Textbox(value="en", label="旁白语言", placeholder="zh-Hans 或 en", min_width=110)
                        with gr.Accordion("高级字段", open=False):
                            advanced = gr.Textbox(value="{}", label="设定补充 (JSON)", lines=3, max_lines=12)
                    with gr.Group(visible=False, elem_classes="workspace-form") as semantic_form:
                        summary = gr.Textbox(label="整体摘要", lines=3, max_lines=8)
                    with gr.Group(visible=False, elem_classes="workspace-form") as item_form:
                        item = gr.Dropdown(choices=[], value=None, label="编辑单个片段或场景", filterable=False)
                        field1 = gr.Textbox(lines=2, max_lines=8)
                        field2 = gr.Textbox(lines=2, max_lines=8)
                        gr.Markdown("每次保存当前选中的一项；新版本不会自动启用。")
                    with gr.Group(visible=False, elem_classes="workspace-form") as import_form:
                        upload = gr.File(file_types=[".mp4"], type="binary", label="已准备的 MP4", min_width=0)
                        gr.Markdown(f"最大 {DEFAULT_MAX_PREPARED_VIDEO_BYTES // 1024**2} MiB；上传后需手动设为活动版本。")
                        confirm = gr.Checkbox(label="我确认文件内容和时间基准与已分析的来源一致。", min_width=0)
                        import_btn = gr.Button("导入 MP4", size="sm")
                        import_note = gr.Textbox(label="导入反馈", show_label=False, container=False,
                                                 visible=False, interactive=False, elem_classes="workspace-notice")
                with gr.Column(scale=1, min_width=0, elem_classes="workspace-panel"):
                    gr.Markdown("### 版本与决定")
                    revision = gr.Dropdown(choices=[], value=None, label="查看版本", filterable=False, min_width=0)
                    roles = gr.Textbox(label="版本状态", lines=3, max_lines=4, interactive=False,
                                       elem_classes="workspace-version-readout")
                    run = gr.Button("运行阶段", interactive=False, visible=False)
                    save = gr.Button("保存新版本", interactive=False, visible=False)
                    select = gr.Button("设为活动版本", interactive=False)
                    approve = gr.Button("批准活动版本", interactive=False, visible=False)
                    gr.Markdown("查看不会改变活动版本。保存只会创建候选版本。", elem_classes="workspace-help")
                    with gr.Accordion("技术详情", open=False):
                        diagnostic = gr.Textbox(label="项目与版本 ID", lines=4, max_lines=6, interactive=False)

        outputs = [memory, edit_data, store, project, refresh, demo_title, create, banner, notice, empty, body,
                   stage, heading, status, player, content, dir_form, semantic_form, item_form, goal, preset,
                   duration, language, advanced, summary, item, field1, field2, import_form, upload, confirm,
                   import_btn, import_note, revision, roles, run, select, approve, save, diagnostic]

        def workspace_view(store_key, project_id=None, stage_key=None, revision_id=None, feedback=""):
            service = stores.get(store_key)
            if service is None:
                choices = []
            else:
                choices = service.list_projects()
            if project_id not in {ident for _, ident in choices}:
                project_id = None
            demo = store_key == "demo"
            result = {
                memory: {"store": store_key, "project": project_id, "stage": stage_key},
                store: gr.update(value=store_key, interactive=True),
                project: gr.update(choices=choices, value=project_id, interactive=True),
                refresh: gr.update(interactive=True), demo_title: gr.update(visible=demo, interactive=True),
                create: gr.update(visible=demo, interactive=True),
                banner: "合成演示 · 使用独立存储和合成素材，不调用外部模型。" if demo
                        else "实际项目 · 这里只显示配置的存储中可重新打开的项目。",
                notice: gr.update(value=feedback, visible=bool(feedback)),
                body: gr.update(visible=bool(project_id)), empty: gr.update(visible=not project_id),
                player: gr.update(value="", visible=False),
            }
            if not project_id:
                return result
            stage_choices = _stage_pairs(service, project_id)
            stage_ids = [ident for _, ident in stage_choices]
            if stage_key not in stage_ids:
                stage_key = stage_ids[0] if stage_ids else "source"
                revision_id = None
            view = service.describe(project_id, stage_key, revision_id)
            payload = view.get("content") or {}
            if not isinstance(payload, dict):
                payload = {}
            revisions = _revision_choices(view.get("revisions", []))
            active_id, selected_id, approved_id = (view.get(key) for key in ("active", "selected", "approved"))
            revision_labels = dict((ident, label) for label, ident in revisions)
            director = stage_key == "director_control"
            semantics = stage_key == "analyze_source" and view.get("can_save")
            items = _edit_items(stage_key, payload) if stage_key in _SCENE_STAGES and view.get("can_save") else {}
            item_choices = [
                (f"{'片段' if semantics else '场景'} {i:02d}", ident) for i, ident in enumerate(items, 1)
            ]
            item_id = item_choices[0][1] if item_choices else None
            first, second = _item_fields(stage_key, items.get(item_id, {}))
            preview = _preview_markup(store_key, project_id, view) if stage_key == "render_preview" else ""
            can_import = bool(view.get("can_import")) and not demo
            number, title, subtitle = _STAGES[stage_key]
            details = [f"项目：{project_id}", f"查看：{selected_id or '—'}", f"活动：{active_id or '—'}", f"批准：{approved_id or '—'}"]
            if stage_key == "source" and payload.get("source_asset_id"):
                details.append(f"来源：{payload['source_asset_id']}")
            elif stage_key == "plan_source":
                for i, scene in enumerate(payload.get("scenes", []), 1):
                    details.append(f"场景 {i:02d} 证据：{'、'.join(scene.get('source_segment_ids', [])) or '无'}")
            # Only fixed stage copy is Markdown; project, media and provider text use plain fields.
            result.update({
                memory: {"store": store_key, "project": project_id, "stage": stage_key},
                stage: gr.update(choices=stage_choices, value=stage_key, interactive=True),
                heading: f"**阶段 {number}**\n\n## {title}\n{subtitle}",
                status: _status_text(view.get("status") or "暂无状态。"),
                content: gr.update(value=_stage_text(stage_key, payload), visible=not director and not preview),
                player: gr.update(value=preview, visible=bool(preview)),
                revision: gr.update(choices=revisions, value=selected_id, interactive=bool(revisions)),
                roles: "\n".join(
                    f"{role}：{revision_labels.get(ident, '—') if ident else '—'}"
                    for role, ident in (("正在查看", selected_id), ("活动版本", active_id), ("已批准", approved_id))
                ),
                diagnostic: "\n".join(details),
                run: gr.update(value=_RUN_LABELS.get(stage_key, "运行阶段"), visible=stage_key in _RUN_LABELS,
                               interactive=bool(view.get("can_run"))),
                select: gr.update(interactive=bool(view.get("can_select")) and selected_id != active_id),
                approve: gr.update(visible=stage_key in {"analyze_source", "plan_source", "build_timeline"},
                                   interactive=bool(view.get("can_approve")) and active_id == selected_id and approved_id != active_id),
                save: gr.update(visible=director or stage_key in _SCENE_STAGES, interactive=bool(view.get("can_save"))),
                dir_form: gr.update(visible=director), semantic_form: gr.update(visible=bool(semantics)),
                goal: payload.get("creative_goal", ""), preset: payload.get("format_preset", "info"),
                duration: payload.get("target_duration_sec"), language: payload.get("narration_language", "en"),
                advanced: json.dumps({key: val for key, val in payload.items() if key not in _DIRECTOR_MAIN | {"schema_version"}},
                                     ensure_ascii=False, indent=2) if director else "{}",
                summary: payload.get("global_summary", ""),
                item_form: gr.update(visible=bool(items)), edit_data: items,
                item: gr.update(choices=item_choices, value=item_id, label="编辑片段" if semantics else "编辑场景"),
                field1: gr.update(value=first, label="片段摘要" if semantics else "旁白"),
                field2: gr.update(value=second, label="画面描述" if semantics else "画面意图"),
                import_form: gr.update(visible=can_import), import_btn: gr.update(interactive=can_import),
                upload: None, confirm: False, import_note: gr.update(value="", visible=False),
            })
            for flag, button in (("can_approve", approve), ("can_select", select), ("can_save", save), ("can_run", run)):
                if view.get(flag) and result[button].get("interactive"):
                    result[button]["variant"] = "primary"
                    break
            for button in (run, select, approve, save):
                result[button].setdefault("variant", "secondary")
            return result

        def read(store_key, project_id=None, stage_key=None, revision_id=None):
            yield {player: gr.update(value="", visible=False)}
            try:
                yield workspace_view(store_key, project_id, stage_key, revision_id)
            except _READ_FAILURES as exc:
                feedback = _action_error(exc)
                yield {body: gr.update(visible=False), empty: gr.update(visible=True),
                       notice: gr.update(value=feedback, visible=True)}

        def restore(saved):
            saved = saved if isinstance(saved, dict) else {}
            store_key = saved.get("store")
            yield from read(store_key if store_key in ("demo", "projects") else "demo", saved.get("project"), saved.get("stage"))

        def choose_item(stage_key, items, item_id):
            return _item_fields(stage_key, items.get(item_id, {}))

        lock = (store, project, refresh, create, stage, revision, run, select, approve, save, import_btn)

        def write(action, store_key, project_id=None, stage_key=None, revision_id=None, *values):
            try:
                if action == "save":
                    g, p, d, lang, ext, overview, unit, v1, v2 = values
                    if stage_key == "director_control":
                        edits = _director_values(g, p, d, lang, ext)
                    elif stage_key == "analyze_source":
                        edits = {"global_summary": overview}
                        if unit:
                            edits["segments"] = [{"segment_id": unit, "semantic_summary": v1, "visual_description": v2}]
                    elif stage_key == "plan_source" and unit:
                        edits = {"scenes": [{"scene_id": unit, "narration": v1 or None, "visual_intent": v2}]}
                    else:
                        raise ValueError("这个阶段没有可保存的编辑。")
                if action == "import" and (not values[0] or not values[1]):
                    raise ValueError("请选择 MP4 并确认它与已分析素材一致。")
            except ValueError as exc:
                target = import_note if action == "import" else notice
                yield {target: gr.update(value=_action_error(exc), visible=True)}
                return

            yield {control: gr.update(interactive=False) for control in lock} | {
                notice: gr.update(value="正在运行…" if action == "run" else "正在处理…", visible=True),
                player: gr.update(value="", visible=False),
            }
            feedback = ""
            failed = False
            try:
                if action == "create":
                    project_id = stores.create_demo((values[0] or "").strip() or "合成演示")
                    stage_key, revision_id = "source", None
                    feedback = "已创建合成演示。各阶段需手动运行和审阅。"
                else:
                    service = stores.get(store_key)
                    if action == "run":
                        task = service.run(project_id, stage_key)
                        outcome = getattr(task.status, "value", task.status)
                        feedback = "运行完成，请检查版本与状态。" if outcome == "succeeded" else "运行未成功，请查看阶段状态。"
                    elif action == "select":
                        service.select(project_id, stage_key, revision_id)
                        feedback = "已设为活动版本。"
                    elif action == "approve":
                        service.approve(project_id, stage_key, revision_id)
                        feedback = "活动版本已批准。"
                    elif action == "save":
                        revision_id = service.save(project_id, stage_key, revision_id, edits).artifact_id
                        feedback = "已保存候选版本，活动版本未变更。"
                    elif action == "import":
                        revision_id = service.import_video(project_id, *values).artifact_id
                        feedback = "MP4 已导入。确认后可将它设为活动版本。"
            except _READ_FAILURES as exc:
                failed = True
                feedback = _action_error(exc)
            try:
                result = workspace_view(store_key, project_id, stage_key, revision_id, feedback)
            except _READ_FAILURES as exc:
                result = {store: gr.update(interactive=True), project: gr.update(interactive=True),
                          refresh: gr.update(interactive=True), create: gr.update(interactive=True),
                          body: gr.update(visible=False), empty: gr.update(visible=True),
                          notice: gr.update(value=_action_error(exc), visible=True)}
            if failed and action == "save":
                for component in (goal, preset, duration, language, advanced, summary, item, field1, field2):
                    result.pop(component, None)
            if failed and action == "import":
                result.pop(upload, None)
                result.pop(confirm, None)
                result[import_note] = gr.update(value=feedback, visible=True)
                result[notice] = gr.update(value="", visible=False)
            if action == "create" and not failed:
                result[demo_title] = gr.update(value="", visible=True, interactive=True)
            yield result

        def create_demo(title):
            yield from write("create", "demo", None, None, None, title)

        def command(action):
            def invoke(*args):
                yield from write(action, *args)
            return invoke

        app.load(restore, memory, outputs, api_name="restore_workspace", **then)
        store.input(read, store, outputs, api_name="switch_store", **then)
        project.input(read, [store, project], outputs, api_name="open_project", **then)
        stage.input(read, [store, project, stage], outputs, api_name="open_stage", **then)
        revision.input(read, [store, project, stage, revision], outputs, api_name="inspect_revision", **then)
        refresh.click(read, [store, project, stage, revision], outputs, api_name="refresh_workspace", **then)
        item.input(choose_item, [stage, edit_data, item], [field1, field2], api_name="choose_edit_item", **then)
        create.click(create_demo, [demo_title], outputs, api_name="create_demo", trigger_mode="once", **then)
        current = [store, project, stage, revision]
        for button, action, name in ((run, "run", "run_stage"), (select, "select", "set_active"), (approve, "approve", "approve_revision")):
            button.click(command(action), current, outputs, api_name=name, trigger_mode="once", **then)
        save.click(command("save"), current + [goal, preset, duration, language, advanced, summary, item, field1, field2],
                   outputs, api_name="save_version", trigger_mode="once", **then)
        import_btn.click(command("import"), current + [upload, confirm], outputs, api_name="import_video", trigger_mode="once", **then)

    return app.queue(max_size=12)
