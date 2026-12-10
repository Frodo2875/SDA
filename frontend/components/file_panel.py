"""Knowledge-base files, lifecycle metadata, upload and version controls."""

import base64
from collections.abc import Callable
from typing import Any

import streamlit as st

from frontend import api_client
from frontend.presentation import label as status_label


ActionHandler = Callable[[dict[str, Any]], None]
FILE_TYPES = {
    "excel": "Excel",
    "word": "Word",
    "pdf": "PDF",
    "image": "图片",
    "presentation": "PPT/PPTX",
    "txt": "TXT",
    "json": "JSON / JSONL",
    "xml": "XML",
    "markdown": "Markdown",
    "csv": "CSV",
}
FILE_TYPE_FILTERS = {
    "全部类型": None,
    "Excel": "excel",
    "Word": "word",
    "PDF": "pdf",
    "图片": "image",
    "PPT/PPTX": "presentation",
    "TXT": "txt",
    "JSON": "json",
    "XML": "xml",
    "Markdown": "markdown",
    "CSV": "csv",
}
SUPPORTED_UPLOAD_EXTENSIONS = [
    "xlsx", "docx", "pdf", "ppt", "pptx", "txt", "json", "jsonl", "ndjson", "xml", "tsv", "md", "markdown", "csv",
    "jpg", "jpeg", "png",
]
LIFECYCLE_LABELS = {
    "uploaded": "已上传",
    "detecting": "检测中",
    "parsing": "解析中",
    "visual_processing": "视觉处理中",
    "ocr_processing": "OCR处理中",
    "layout_processing": "Layout处理中",
    "indexing": "索引中",
    "reprocessing": "重新解析中",
    "reindexing": "重新索引中",
    "queryable": "可查询",
    "processing": "处理中",
    "ready": "可用",
    "failed": "失败",
    "deleted": "已删除",
    "cleanup_failed": "清理失败",
}
LIFECYCLE_FILTERS = {
    "全部状态": None,
    "UPLOADED": "uploaded",
    "DETECTING": "detecting",
    "PARSING": "parsing",
    "VISUAL_PROCESSING": "visual_processing",
    "OCR_PROCESSING": "ocr_processing",
    "LAYOUT_PROCESSING": "layout_processing",
    "INDEXING": "indexing",
    "QUERYABLE": "queryable",
    "READY（兼容）": "ready",
    "FAILED": "failed",
}


def format_file_size(value: Any) -> str:
    size = max(0, int(value or 0))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def file_card_fields(item: dict[str, Any]) -> dict[str, str]:
    lifecycle = str(
        item.get("canonical_status") or item.get("lifecycle_status") or "—"
    ).casefold()
    return {
        "file_name": str(item.get("file_name") or "未命名文件"),
        "file_type": FILE_TYPES.get(item.get("file_type"), str(item.get("file_type") or "未知")),
        "size": format_file_size(item.get("size")),
        "created_time": str(item.get("created_time") or item.get("uploaded_at") or "—"),
        "lifecycle_status": LIFECYCLE_LABELS.get(lifecycle, lifecycle),
        "index_status": status_label(item.get("index_status") or "—"),
        "queryable": "是" if item.get("queryable") else "否",
    }


def file_operation_capabilities(item: dict[str, Any]) -> dict[str, bool]:
    """Keep UI affordances aligned with server-side file operation rules."""
    available = bool(item.get("file_id")) and str(
        item.get("lifecycle_status") or ""
    ).casefold() != "deleted"
    document = item.get("file_type") in {
        "word", "pdf", "image", "presentation", "txt", "json", "xml", "markdown",
    }
    return {
        "details": available,
        "preview": available,
        "reprocess": available and document,
        "reindex": available and document,
        "delete": available
        and item.get("source_type") == "upload"
        and bool(item.get("deletable")),
    }


def filter_files_by_lifecycle(
    files: list[dict[str, Any]], selected_label: str
) -> list[dict[str, Any]]:
    expected = LIFECYCLE_FILTERS.get(selected_label)
    if expected is None:
        return files
    return [
        item
        for item in files
        if str(item.get("lifecycle_status") or "").casefold() == expected
        or str(item.get("canonical_status") or "").casefold() == expected
    ]


def file_detail_sections(
    detail: dict[str, Any], versions: list[dict[str, Any]] | None = None
) -> dict[str, dict[str, Any]]:
    """Map API fields to type-specific V3 detail rows without inventing values."""
    file_type = detail.get("file_type")
    if file_type == "pdf":
        summary = detail.get("document_summary") or {}
        return {"PDF": {
            "页数": detail.get("page_count", summary.get("page_count", "暂无数据")),
            "OCR状态": detail.get("ocr_status", "暂无数据"),
            "Layout状态": detail.get("layout_status", "暂无数据"),
            "Block数量": detail.get("block_count", summary.get("block_count", "暂无数据")),
            "Chunk数量": detail.get("chunk_count", summary.get("chunk_count", "暂无数据")),
        }}
    if file_type == "excel":
        schema = detail.get("schema_summary") or {}
        sheets = schema.get("sheets") or []
        return {"Excel": {
            "Sheet": ", ".join(str(item.get("sheet_name")) for item in sheets) or "暂无数据",
            "Schema": "已识别" if schema else "暂无数据",
            "字段": schema.get("field_count", "暂无数据"),
            "质量检查结果": detail.get("quality_status", "暂无检查结果"),
        }}
    if file_type == "word":
        version_rows = versions or []
        latest = version_rows[-1] if version_rows else None
        return {"Word": {
            "版本": latest.get("version_number") if latest else "暂无版本",
            "Diff": detail.get("diff_status", "操作确认时展示"),
            "写入状态": detail.get("write_status", "无待执行写入"),
        }}
    if file_type == "image":
        return {"图片": {
            "格式": detail.get("image_format", "暂无数据"),
            "MIME": detail.get("mime_type", "暂无数据"),
            "尺寸": (
                f"{detail.get('width')} × {detail.get('height')}"
                if detail.get("width") and detail.get("height") else "暂无数据"
            ),
            "输入路由": detail.get("input_route", "暂无数据"),
            "视觉状态": detail.get("visual_status", "暂无数据"),
        }}
    return {}


def render_file_panel(
    *,
    files: list[dict[str, Any]],
    session_id: str,
    uploader_version: int,
    upload_notice: list[dict[str, Any]] | None,
    files_error: str | None,
    on_upload: Callable[[list[Any]], None],
    on_refresh: Callable[[], None],
    on_version_action: ActionHandler,
    upload_extensions: list[str] | None = None,
    uploader_key: str | None = None,
) -> None:
    st.subheader("文件管理")
    uploaded = st.file_uploader(
        "拖拽或选择多个材料",
        type=upload_extensions or SUPPORTED_UPLOAD_EXTENSIONS,
        accept_multiple_files=True,
        help=(
            "支持 Excel、Word、PDF、PPT/PPTX、TXT、JSON、CSV、JPG、JPEG 和 PNG。"
            "文件将逐个上传并显示结果。"
        ),
        key=uploader_key or f"material-uploader-{uploader_version}",
    )
    if st.button(
        "上传所选文件",
        type="primary",
        use_container_width=True,
        disabled=not uploaded,
    ):
        on_upload(list(uploaded or []))
    for outcome in upload_notice or []:
        renderer = st.success if outcome.get("status") == "success" else st.error
        renderer(f"{outcome.get('file_name', '文件')}：{outcome.get('message', '')}")
    if st.button("刷新文件列表", use_container_width=True, icon="🔄"):
        on_refresh()
    with st.container(key="sda-file-toolbar"):
        render_filters()
    if st.button("应用搜索 / 筛选 / 排序"):
        on_refresh()
    if files_error:
        st.warning(files_error)
        return
    if not files:
        filtered = (st.session_state.get("workspace_search") or
                    st.session_state.get("workspace_file_type", "全部类型") != "全部类型" or
                    st.session_state.get("workspace_lifecycle", "全部状态") != "全部状态")
        st.info("没有符合筛选条件的文件，可调整条件后重试。" if filtered else "当前没有可用材料文件。")
        return
    for source_type, title in (("system", "系统文件"), ("upload", "上传文件")):
        group = [item for item in files if item.get("source_type") == source_type]
        if not group:
            continue
        st.markdown(f"#### {title}")
        for item in group:
            _render_file(item, session_id, on_refresh, on_version_action)


def render_filters() -> None:
    """Compact visual controls using the existing filter keys and callbacks."""
    st.text_input(
        "搜索文件名",
        key="workspace_search",
        placeholder="输入文件名关键词",
    )
    filter_columns = st.columns(3)
    filter_columns[0].selectbox(
        "文件类型",
        list(FILE_TYPE_FILTERS),
        key="workspace_file_type",
    )
    filter_columns[1].selectbox(
        "处理状态",
        list(LIFECYCLE_FILTERS),
        format_func=lambda value: status_label(LIFECYCLE_FILTERS[value]) if LIFECYCLE_FILTERS[value] else "全部状态",
        key="workspace_lifecycle",
    )
    filter_columns[2].selectbox(
        "排序",
        [
            "登记时间（新到旧）",
            "登记时间（旧到新）",
            "文件大小（大到小）",
            "文件大小（小到大）",
        ],
        key="workspace_sort",
    )


def _render_file(
    item: dict[str, Any],
    session_id: str,
    on_refresh: Callable[[], None],
    on_version_action: ActionHandler,
) -> None:
    with st.container(border=True):
        fields = file_card_fields(item)
        capabilities = file_operation_capabilities(item)
        st.markdown(f"**{fields['file_name']}**")
        st.caption(f"{fields['file_type']} · {fields['size']}")
        st.markdown(f"`{fields['lifecycle_status']}` · `索引 {fields['index_status']}`")
        st.caption(f"上传/登记时间：{fields['created_time']}")
        with st.expander("文件信息"):
            st.caption(f"可查询：{fields['queryable']} · 来源：{'系统' if item.get('source_type') == 'system' else '上传'}")
            schema = item.get("schema_summary") or {}
            if item.get("file_type") == "excel":
                st.caption(f"Sheet：{schema.get('sheet_count', '—')} · 字段：{schema.get('field_count', '—')} · 数据行：{schema.get('row_count', '—')}")
            if item.get("file_type") in {"word", "pdf", "image"}:
                st.caption(f"文档索引状态：{item.get('index_status', '—')}")
        error_summary = item.get("error_summary") or {}
        if error_summary:
            st.error(
                f"最近操作失败（{error_summary.get('failure_stage') or 'unknown'}）："
                f"{error_summary.get('message') or error_summary.get('error_code') or '未知错误'}"
            )
        notice = st.session_state.pop(
            f"workspace-operation-notice-{item.get('file_id')}", None
        )
        if notice:
            (st.success if notice.get("ok") else st.error)(notice.get("message", ""))

        view_columns = st.columns(2)
        if capabilities["details"] and view_columns[0].button(
            "查看详情", key=f"details-{item['file_id']}", use_container_width=True
        ):
            st.session_state.workspace_selected_file_id = item["file_id"]
            st.rerun()
        if capabilities["preview"] and view_columns[1].button(
            "快速预览", key=f"preview-{item['file_id']}", use_container_width=True
        ):
            st.session_state.workspace_preview_file_id = item["file_id"]
            st.rerun()
        if st.session_state.get("workspace_selected_file_id") == item.get("file_id"):
            _render_file_details(item["file_id"])
        if st.session_state.get("workspace_preview_file_id") == item.get("file_id"):
            _render_file_preview(item["file_id"])

        if capabilities["reprocess"] or capabilities["reindex"]:
            processing_columns = st.columns(2)
            if processing_columns[0].button(
                "重新解析", key=f"reprocess-{item['file_id']}", use_container_width=True
            ):
                _run_document_operation(
                    item,
                    label="重新解析",
                    status="REPROCESSING",
                    operation=api_client.reprocess_file,
                    on_refresh=on_refresh,
                )
            if processing_columns[1].button(
                "重新索引", key=f"reindex-{item['file_id']}", use_container_width=True
            ):
                _run_document_operation(
                    item,
                    label="重新索引",
                    status="REINDEXING",
                    operation=api_client.reindex_file,
                    on_refresh=on_refresh,
                )
        elif item.get("file_type") in {"excel", "csv"}:
            st.caption("表格上传后即可查询。")

        if capabilities["delete"] and st.button(
            "删除文件",
            key=f"delete-{item['file_id']}",
            use_container_width=True,
        ):
            try:
                on_version_action(api_client.prepare_delete(item["file_id"], session_id))
            except RuntimeError as exc:
                st.error(str(exc))
        elif item.get("source_type") == "system":
            st.caption("系统固定文件受保护，不提供删除入口。")
        if item.get("file_type") == "word" and item.get("writable") and item.get("file_id"):
            if item.get("has_edited_copy"):
                st.link_button("下载 Word 编辑副本", f"{api_client.BASE_URL}/api/files/{item['file_id']}/edited-copy")
            _render_versions(item, session_id, on_version_action)


def _render_file_details(file_id: str) -> None:
    with st.expander("文件详情", expanded=True):
        try:
            detail = api_client.get_file_detail(file_id)
        except RuntimeError as exc:
            st.warning(str(exc))
            return
        st.markdown(f"**基本信息**：{detail.get('file_name', '—')}")
        st.caption(
            f"类型：{FILE_TYPES.get(detail.get('file_type'), detail.get('file_type', '—'))} · "
            f"大小：{int(detail.get('size') or 0):,} bytes · "
            f"登记时间：{detail.get('created_time') or '—'}"
        )
        st.markdown(
            f"**状态**：处理状态 `{detail.get('canonical_status') or detail.get('lifecycle_status', '—')}` · "
            f"解析 `{detail.get('parse_status', '—')}` · "
            f"索引 `{detail.get('index_status', '—')}`"
        )
        error_summary = detail.get("error_summary") or {}
        if error_summary:
            st.error(
                f"错误阶段：{error_summary.get('failure_stage') or 'unknown'} · "
                f"{error_summary.get('message') or error_summary.get('error_code') or '未知错误'}"
            )
        versions = []
        if detail.get("file_type") == "word":
            try:
                versions = api_client.list_versions(file_id)
            except RuntimeError:
                versions = []
        for title, rows in file_detail_sections(detail, versions).items():
            st.markdown(f"**{title} 详情**")
            for label, value in rows.items():
                st.caption(f"{label}：{value}")


def _render_file_preview(file_id: str) -> None:
    with st.expander("快速预览", expanded=True):
        try:
            preview = api_client.get_file_preview(file_id)
        except RuntimeError as exc:
            st.warning(str(exc))
            return
        if preview.get("preview_type") == "image":
            try:
                content = base64.b64decode(preview.get("content_base64") or "", validate=True)
            except (ValueError, TypeError):
                st.warning("图片预览数据无效。")
            else:
                st.image(
                    content,
                    caption=(
                        f"{preview.get('file_name', '图片')} · "
                        f"{preview.get('width', '—')} × {preview.get('height', '—')}"
                    ),
                    use_container_width=True,
                )
        elif preview.get("preview_type") == "table":
            for sheet in preview.get("sheets") or []:
                st.markdown(f"**Sheet：{sheet.get('sheet_name', '—')}**")
                st.dataframe(sheet.get("rows") or [], use_container_width=True)
        else:
            for item in preview.get("items") or []:
                st.caption(item.get("location") or "内容")
                st.code(str(item.get("text") or "（空）"), language=None)
        if preview.get("truncated"):
            st.caption("预览已按安全上限截断。")


def _run_document_operation(
    item: dict[str, Any],
    *,
    label: str,
    status: str,
    operation: Callable[[str], dict[str, Any]],
    on_refresh: Callable[[], None],
) -> None:
    file_id = item["file_id"]
    status_box = st.status(
        f"{label}中：{item.get('file_name', file_id)} · {status}", expanded=True
    )
    try:
        result = operation(file_id)
        message = result.get("message") or f"{label}完成"
        st.session_state[f"workspace-operation-notice-{file_id}"] = {
            "ok": True,
            "message": message,
        }
        status_box.update(label=f"{label}完成 · QUERYABLE", state="complete")
    except RuntimeError as exc:
        st.session_state[f"workspace-operation-notice-{file_id}"] = {
            "ok": False,
            "message": str(exc),
        }
        status_box.update(label=f"{label}失败", state="error")
    on_refresh()


def _render_versions(
    item: dict[str, Any], session_id: str, on_version_action: ActionHandler
) -> None:
    with st.expander("历史版本"):
        try:
            versions = api_client.list_versions(item["file_id"])
        except RuntimeError as exc:
            st.warning(str(exc))
            return
        if st.button("撤销最近修改", key=f"undo-{item['file_id']}", use_container_width=True):
            try:
                on_version_action(api_client.prepare_undo(item["file_id"], session_id))
            except RuntimeError as exc:
                st.error(str(exc))
        if not versions:
            st.caption("暂无版本记录。")
            return
        for version in reversed(versions):
            columns = st.columns([3, 1])
            columns[0].caption(
                f"v{version.get('version_number')} · {version.get('change_type')} · "
                f"{version.get('created_at')}"
            )
            if columns[1].button("恢复版本", key=f"rollback-{version['version_id']}"):
                try:
                    on_version_action(
                        api_client.prepare_rollback(
                            item["file_id"], version["version_id"], session_id
                        )
                    )
                except RuntimeError as exc:
                    st.error(str(exc))
