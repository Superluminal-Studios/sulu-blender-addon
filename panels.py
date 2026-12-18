from __future__ import annotations

import bpy
import addon_utils

from .utils.version_utils import get_blender_version_string, blender_version_status
from .constants import DEFAULT_ADDONS
from .storage import Storage
from .updater import draw_notice
from .preferences import refresh_jobs_collection, draw_header_row
from .preferences import draw_login
from .icons import get_icon_id, get_fallback_icon

from .utils.job_list import get_indexed_item
from .utils.project_scan import human_shorten, scan_dependencies_fast
from .production_handoff import (
    get_handoff_runtime_snapshot,
    handoff_auth_scope_from_storage,
)

addons_to_send: list[str] = []

# -----------------------------------------------------------------------------
# Enabled add-ons UI (sorted + scrollable, uses built-in UIList search)
# -----------------------------------------------------------------------------

# Cache for enabled addons list to avoid expensive rebuilds on every draw
_addon_cache: dict = {
    "enabled_set": None,  # frozenset of enabled addon module names
    "addon_list": [],     # list of (module_name, pretty_label) tuples
}

_project_scan_cache: dict = {
    "blend_path": None,
    "summary": None,
}


def _cached_project_scan():
    blend_path = str(getattr(bpy.data, "filepath", "") or "")
    if _project_scan_cache["blend_path"] != blend_path:
        return None
    return _project_scan_cache["summary"]


class SUPERLUMINAL_OT_RefreshProjectScan(bpy.types.Operator):
    """Check project dependencies after an explicit user request."""

    bl_idname = "superluminal.refresh_project_scan"
    bl_label = "Check Project Dependencies"

    def execute(self, context):
        scene = getattr(context, "scene", None)
        props = getattr(scene, "superluminal_settings", None)
        if props is None or props.upload_type != "PROJECT":
            self.report({"INFO"}, "Dependency checking only applies to Project uploads.")
            return {"CANCELLED"}

        try:
            summary = scan_dependencies_fast()
        except Exception as exc:
            self.report({"ERROR"}, f"Could not check project dependencies: {exc}")
            return {"CANCELLED"}

        _project_scan_cache["blend_path"] = str(bpy.data.filepath or "")
        _project_scan_cache["summary"] = summary
        if context.area:
            context.area.tag_redraw()

        cross_drive_count = summary.cross_drive_count()
        if cross_drive_count:
            self.report(
                {"WARNING"},
                f"Found {cross_drive_count} dependencies on other drives.",
            )
        else:
            self.report({"INFO"}, "Project dependencies use the same drive.")
        return {"FINISHED"}


class SUPERLUMINAL_PG_AddonItem(bpy.types.PropertyGroup):
    module: bpy.props.StringProperty()
    label: bpy.props.StringProperty()


def _gather_enabled_addons_sorted() -> list[tuple[str, str]]:
    """Return enabled add-ons as (module_name, pretty_label), sorted by pretty_label.

    Uses a module lookup dict for O(n+m) instead of O(n*m) performance.
    """
    enabled: list[tuple[str, str]] = []

    # Build a lookup dict from module name -> module object (O(m) once)
    module_lookup: dict = {m.__name__: m for m in addon_utils.modules()}

    for addon in bpy.context.preferences.addons:
        mod_name = addon.module

        if mod_name == __package__:
            continue
        if mod_name in DEFAULT_ADDONS:
            continue

        mod = module_lookup.get(mod_name)
        pretty = (
            addon_utils.module_bl_info(mod).get("name", mod_name) if mod else mod_name
        )

        enabled.append((mod_name, pretty))

    # Sort by the displayed label (case-insensitive), then module name for stability.
    enabled.sort(key=lambda it: (it[1].casefold(), it[0].casefold()))
    return enabled


def _rebuild_enabled_addons_ui_cache(context) -> None:
    """Rebuild WindowManager cache collection for the UIList.

    Only rebuilds if the set of enabled addons has changed since last call.
    """
    # Build current set of enabled addon names (fast check)
    current_enabled = frozenset(
        addon.module for addon in bpy.context.preferences.addons
        if addon.module != __package__ and addon.module not in DEFAULT_ADDONS
    )

    # Skip rebuild if nothing changed
    if current_enabled == _addon_cache["enabled_set"]:
        return

    # Cache miss - rebuild the list
    _addon_cache["enabled_set"] = current_enabled
    _addon_cache["addon_list"] = _gather_enabled_addons_sorted()

    wm = context.window_manager
    items = wm.superluminal_ui_addons

    items.clear()

    for mod_name, pretty in _addon_cache["addon_list"]:
        it = items.add()
        it.module = mod_name
        it.label = pretty

    # Clamp index
    if wm.superluminal_ui_addons_index >= len(items):
        wm.superluminal_ui_addons_index = max(0, len(items) - 1)


class SUPERLUMINAL_UL_addon_items(bpy.types.UIList):
    """Scrollable list for enabled add-ons (built-in search works via filter_items)."""

    def draw_item(
        self,
        context,
        layout,
        data,
        item,
        icon,
        active_data,
        active_propname,
        index,
    ):
        # item is SUPERLUMINAL_PG_AddonItem
        if self.layout_type in {"DEFAULT", "COMPACT"}:
            enabled = item.module in addons_to_send

            row = layout.row(align=True)
            op = row.operator(
                ToggleAddonSelectionOperator.bl_idname,
                text="",
                icon="CHECKBOX_HLT" if enabled else "CHECKBOX_DEHLT",
                emboss=False,
            )
            op.addon_name = item.module
            row.label(text=item.label)
        else:
            layout.label(text=item.label)

    def filter_items(self, context, data, propname):
        """
        Hook up Blender's built-in template_list search (filter_name) + optional alpha sorting.
        This is what makes the built-in search bar actually filter the list.
        """
        items = getattr(data, propname)
        helper = bpy.types.UI_UL_list

        flt_flags = [self.bitflag_filter_item] * len(items)
        flt_neworder: list[int] = []

        # Text filter (built-in search field)
        if self.filter_name:
            needle = self.filter_name.casefold().strip()
            for i, it in enumerate(items):
                label = (getattr(it, "label", "") or "").casefold()
                module = (getattr(it, "module", "") or "").casefold()
                if needle in label or needle in module:
                    flt_flags[i] = self.bitflag_filter_item
                else:
                    flt_flags[i] = 0

        # Optional alpha sort toggle (built-in)
        if self.use_filter_sort_alpha:
            flt_neworder = helper.sort_items_by_name(items, "label")
            if self.use_filter_sort_reverse:
                flt_neworder.reverse()

        return flt_flags, flt_neworder


def _read_addons_from_scene(scene: bpy.types.Scene) -> None:
    """Refresh the in-memory list from the scene property (read-only)."""
    props = scene.superluminal_settings
    addons_to_send.clear()
    addons_to_send.extend([m for m in props.included_addons.split(";") if m])


# Operators
class ToggleAddonSelectionOperator(bpy.types.Operator):
    """Select or deselect an add-on for inclusion in the upload"""

    bl_idname = "superluminal.toggle_addon_selection"
    bl_label = "Toggle add-on selection"

    addon_name: bpy.props.StringProperty()

    def execute(self, context):
        if self.addon_name in addons_to_send:
            addons_to_send.remove(self.addon_name)
        else:
            addons_to_send.append(self.addon_name)

        # write back to .blend (allowed in operator context)
        context.scene.superluminal_settings.included_addons = ";".join(addons_to_send)
        if context.area:
            context.area.tag_redraw()
        return {"FINISHED"}


# Main panel


class SUPERLUMINAL_PT_RenderPanel(bpy.types.Panel):
    bl_idname = "SUPERLUMINAL_PT_RenderPanel"
    bl_label = " Superluminal Render"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"

    def draw_header(self, context):
        icon_id = get_icon_id("LOGO")
        if icon_id:
            self.layout.label(text="", icon_value=icon_id)
        else:
            self.layout.label(text="", icon=get_fallback_icon("LOGO"))

    def draw(self, context):
        # Keep the parent panel minimal; put content in sub-panels
        scene = context.scene
        _read_addons_from_scene(scene)  # keep runtime list fresh

        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        prefs = context.preferences.addons[__package__].preferences
        props = scene.superluminal_settings

        logged_in = bool(Storage.data.get("user_token"))
        projects_ok = len(Storage.data.get("projects", [])) > 0

        draw_notice(layout)

        if not logged_in:
            box = layout.box()
            draw_login(box)
            return

        if logged_in and projects_ok:
            row = layout.row(align=True)
            row.prop(prefs, "project_id", text="Project")
            row.operator("superluminal.fetch_projects", text="", icon="FILE_REFRESH")
        else:
            row = layout.row(align=True)
            row.operator("superluminal.open_projects_web_page", text="Create Project")
            row.operator("superluminal.fetch_projects", text="", icon="FILE_REFRESH")

        # Job name toggle + field
        box = layout.box()
        col = box.column()
        col.prop(props, "use_file_name", text="Use file name")
        sub = col.column()
        sub.active = not props.use_file_name
        sub.prop(props, "job_name", text="Job name")

        # Frame range controls (apply to Animation submissions)
        box = layout.box()
        col = box.column()
        col.prop(props, "use_scene_frame_range", text="Use scene frame range")

        sub = col.column()
        range_col = sub.column(align=True)
        if props.use_scene_frame_range:
            # Show actual Scene range in disabled fields
            sub.enabled = False
            range_col.prop(scene, "frame_start", text="Start")
            range_col.prop(scene, "frame_end", text="End")
            sub.prop(scene, "frame_step", text="Stepping")
        else:
            range_col.prop(props, "frame_start", text="Start")
            range_col.prop(props, "frame_end", text="End")
            sub.prop(props, "frame_stepping_size", text="Stepping")

        col.prop(props, "render_order", text="Render Pattern")

        row = layout.row(align=True)
        row.prop(props, "image_format", text="Image format")

        # Submit buttons — same formatting as Download button (plain row)
        VIDEO_FORMATS = {"FFMPEG", "AVI_JPEG", "AVI_RAW"}
        effective_format = (
            scene.render.image_settings.file_format
            if props.image_format == "SCENE"
            else props.image_format
        )
        using_video_format = effective_format in VIDEO_FORMATS

        row = layout.row(align=True)
        row.enabled = logged_in and projects_ok and not using_video_format

        op_still = row.operator(
            "superluminal.submit_job", text="Submit Still", icon="RENDER_STILL"
        )
        op_still.mode = "STILL"

        op_anim = row.operator(
            "superluminal.submit_job", text="Submit Animation", icon="RENDER_ANIMATION"
        )
        op_anim.mode = "ANIMATION"

        if hasattr(props, "download_after_submit") and hasattr(
            props,
            "create_mp4_after_download",
        ):
            download_col = layout.column(align=True)
            download_col.prop(
                props,
                "download_after_submit",
                text="Download as frames finish",
            )
            download_path = download_col.row(align=True)
            download_path.active = props.download_after_submit
            download_path.prop(props, "download_path", text="Save to")
            create_video = download_col.row(align=True)
            create_video.active = props.download_after_submit
            create_video.prop(
                props,
                "create_mp4_after_download",
                text="Create MP4 when finished",
            )
        else:
            update_warning = layout.row()
            update_warning.alert = True
            update_warning.label(
                text="Add-on update incomplete. Restart Blender after reinstalling.",
                icon="ERROR",
            )

        if using_video_format:
            r = layout.row()
            r.alert = True  # make warning red
            if props.image_format == "SCENE":
                r.label(
                    text=f"Video formats not supported. Scene output is {scene.render.image_settings.file_format}.",
                    icon="ERROR",
                )
            else:
                r.label(
                    text=f"Video formats not supported ({effective_format}).",
                    icon="ERROR",
                )

        # Fixed-height unsaved-changes row (plain row)
        warn_row = layout.row()
        if bpy.data.is_dirty:
            warn_row.alert = True  # make warning red
            warn_row.label(
                text="Unsaved changes may not be included in the render job.",
                icon="ERROR",
            )
        else:
            warn_row.label(text="")  # placeholder keeps panel height stable


class SUPERLUMINAL_PT_UploadSettings(bpy.types.Panel):
    bl_idname = "SUPERLUMINAL_PT_UploadSettings"
    bl_label = "Upload Settings"
    bl_parent_id = "SUPERLUMINAL_PT_RenderPanel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 10

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        props = context.scene.superluminal_settings

        # Upload type selector (always visible)
        layout.prop(props, "upload_type", text="Upload type")

        # Cross-drive dependency warning (only relevant to Project uploads)
        if props.upload_type == "PROJECT":
            summary = _cached_project_scan()
            check_row = layout.row(align=True)
            check_row.operator(
                "superluminal.refresh_project_scan",
                text=(
                    "Check Dependency Drives"
                    if summary is None
                    else "Refresh Dependency Check"
                ),
                icon="FILE_REFRESH",
            )
            if not bpy.data.is_saved:
                info_row = layout.row()
                info_row.alert = True  # treat as warning for visibility
                info_row.label(
                    text="Save your .blend for accurate project root detection.",
                    icon="ERROR",
                )
            if summary is not None and summary.cross_drive_count() > 0:
                box = layout.box()
                box.alert = True  # make warning red
                box.label(
                    text="Some dependencies are on a different drive and are excluded from Project uploads.",
                    icon="ERROR",
                )
                box.label(
                    text="Move assets to the same drive, or switch upload type to Zip."
                )
                # show a few examples
                for p in summary.examples_other_roots(3):
                    box.label(text=human_shorten(p), icon="LIBRARY_DATA_BROKEN")
                if summary.cross_drive_count() > 3:
                    box.label(text=f"…and {summary.cross_drive_count() - 3} more")

        # Only show project-path options when 'Project' is selected
        if props.upload_type == "PROJECT":
            col = layout.column()
            col.prop(props, "automatic_project_path")

            sub = col.column()
            sub.active = not props.automatic_project_path
            sub.prop(props, "custom_project_path")

            # Warning if automatic is disabled but no custom path is set
            if not props.automatic_project_path:
                custom_path = str(props.custom_project_path or "").strip()
                if not custom_path:
                    warn_box = col.box()
                    warn_row = warn_box.row()
                    warn_row.alert = True
                    warn_row.label(text="Custom project path is empty. Turn on automatic project path or select a folder.", icon="ERROR")


class SUPERLUMINAL_PT_IncludeAddons(bpy.types.Panel):
    bl_idname = "SUPERLUMINAL_PT_IncludeAddons"
    bl_label = "Include Enabled Addons"
    bl_parent_id = "SUPERLUMINAL_PT_UploadSettings"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False

        _read_addons_from_scene(context.scene)

        wm = context.window_manager
        _rebuild_enabled_addons_ui_cache(context)

        if len(wm.superluminal_ui_addons) == 0:
            layout.label(text="No add-ons enabled", icon="INFO")
            return

        # Blender supplies search and sort controls when filter_items is implemented.
        layout.template_list(
            "SUPERLUMINAL_UL_addon_items",
            "",
            wm,
            "superluminal_ui_addons",
            wm,
            "superluminal_ui_addons_index",
            rows=8,
        )


class SUPERLUMINAL_PT_RenderNode(bpy.types.Panel):
    bl_idname = "SUPERLUMINAL_PT_RenderNode"
    bl_label = "Render Node Settings"
    bl_parent_id = "SUPERLUMINAL_PT_RenderPanel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 20
    blender_version = get_blender_version_string()

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        props = context.scene.superluminal_settings

        status = blender_version_status()
        if status:
            layout.label(text=status, icon="INFO")
            layout.operator("superluminal.fetch_projects", text="Refresh Projects")
            return

        # Blender version (auto toggle + version enum)
        col = layout.column()
        col.prop(
            props,
            "auto_determine_blender_version",
            text=f"Use Current Blender Version [{self.blender_version}]",
        )
        sub = col.column()
        sub.active = not props.auto_determine_blender_version
        sub.prop(props, "blender_version", text="Blender Version")


class SUPERLUMINAL_PT_RenderNode_Experimental(bpy.types.Panel):
    """Separate sub-panel to mirror native grouping."""

    bl_idname = "SUPERLUMINAL_PT_RenderNode_Experimental"
    bl_label = "Experimental"
    bl_parent_id = "SUPERLUMINAL_PT_RenderNode"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        props = context.scene.superluminal_settings

        col = layout.column()
        col.prop(props, "ignore_errors", text="Finish frame when errored")
        col.prop(props, "use_bserver", text="Persistence engine")


class SUPERLUMINAL_PT_Jobs(bpy.types.Panel):
    bl_idname = "SUPERLUMINAL_PT_Jobs"
    bl_label = "Manage & Download"
    bl_parent_id = "SUPERLUMINAL_PT_RenderPanel"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "render"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 30

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        scene = context.scene
        props = scene.superluminal_settings
        wm_props = scene.sulu_wm_settings
        prefs = context.preferences.addons[__package__].preferences

        refresh_jobs_collection(prefs)

        logged_in = bool(Storage.data.get("user_token"))
        jobs_ok = len(prefs.jobs) > 0
        jobs_updating = bool(
            getattr(Storage, "jobs_updating", False)
            or getattr(Storage, "projects_updating", False)
        )

        tools = layout.row(align=True)
        tools.use_property_split = False
        tools.use_property_decorate = False
        tools.separator_spacer()
        tools.prop(wm_props, "live_job_updates", text="Auto refresh")
        refresh_row = tools.row(align=True)
        refresh_row.enabled = not jobs_updating
        refresh_row.operator("superluminal.fetch_project_jobs", text="", icon="FILE_REFRESH")
        tools.separator()
        tools.menu("SUPERLUMINAL_MT_job_columns", text="", icon="DOWNARROW_HLT")

        if logged_in:
            handoff_box = layout.box()
            handoff_box.use_property_split = False
            handoff_box.label(text="Web Handoff Reference", icon="LINKED")
            wm = context.window_manager
            input_row = handoff_box.row(align=True)
            if hasattr(wm, "superluminal_handoff_input"):
                input_row.prop(wm, "superluminal_handoff_input", text="")
            paste_op = input_row.operator(
                "superluminal.apply_production_handoff",
                text="",
                icon="PASTEDOWN",
            )
            paste_op.from_clipboard = True
            apply_op = input_row.operator(
                "superluminal.apply_production_handoff",
                text="Apply",
                icon="CHECKMARK",
            )
            apply_op.from_clipboard = False

            try:
                auth_scope = handoff_auth_scope_from_storage()
            except RuntimeError:
                auth_scope = None
            snapshot = (
                get_handoff_runtime_snapshot(auth_scope)
                if auth_scope is not None
                else None
            )
            if snapshot and snapshot.error_message:
                err_row = handoff_box.row()
                err_row.alert = True
                err_row.label(text=snapshot.error_message, icon="ERROR")
            elif snapshot and snapshot.resolved is not None:
                resolved = snapshot.resolved
                handoff_box.label(
                    text=f"Job: {resolved.job_name} ({resolved.job_id})",
                    icon="CHECKMARK",
                )
                context_parts = []
                if resolved.task_id:
                    context_parts.append(f"Task {resolved.task_id}")
                if resolved.revision_id:
                    rev_text = (
                        f"Rev #{resolved.revision_number} ({resolved.revision_id})"
                        if resolved.revision_number is not None
                        else f"Rev {resolved.revision_id}"
                    )
                    context_parts.append(rev_text)
                if resolved.target_frame is not None:
                    context_parts.append(f"Frame {resolved.target_frame}")
                if context_parts:
                    handoff_box.label(text=" | ".join(context_parts), icon="SEQUENCE")

                local_status = snapshot.local_status
                if local_status is not None:
                    if local_status.status == "ready":
                        open_label = (
                            f"Open Frame {local_status.target_frame}"
                            if local_status.target_frame is not None
                            else "Open Handoff Frame"
                        )
                        handoff_box.operator(
                            "superluminal.open_handoff_frame",
                            text=open_label,
                            icon="IMAGE_DATA",
                        )
                    else:
                        status_row = handoff_box.row()
                        status_row.alert = local_status.status in {
                            "interrupted_download",
                            "wrong_job",
                            "unsafe_path",
                        }
                        status_row.label(
                            text=local_status.message,
                            icon="ERROR" if status_row.alert else "INFO",
                        )
                        if local_status.resumable:
                            dl_op = handoff_box.operator(
                                "superluminal.download_job",
                                text=(
                                    "Resume Download"
                                    if local_status.status == "interrupted_download"
                                    else "Download Job Output"
                                ),
                                icon="IMPORT",
                            )
                            dl_op.job_id = resolved.job_id
                            dl_op.job_name = resolved.job_name

        col = layout.column()
        if jobs_updating:
            status = col.row(align=True)
            status.use_property_split = False
            status.label(text="Updating jobs...", icon="TIME")
        elif Storage.last_refresh_error:
            status = col.row(align=True)
            status.use_property_split = False
            status.alert = True
            status.label(text=Storage.last_refresh_error, icon="ERROR")

        col.enabled = logged_in and (jobs_ok or jobs_updating)
        draw_header_row(col, prefs)

        if not logged_in or (not jobs_ok and not jobs_updating):
            box = col.box()
            if not logged_in:
                box.alert = True
                box.label(text="Sign in to see your jobs.", icon="ERROR")
            elif not jobs_ok:
                box.label(text="No jobs found in selected project.", icon="INFO")
            return

        col.template_list(
            "SUPERLUMINAL_UL_job_items",
            "",
            prefs,
            "jobs",
            prefs,
            "active_job_index",
            rows=3,
        )

        job_id, job_name, job_status = "", "", ""
        selected_job = get_indexed_item(prefs.jobs, prefs.active_job_index)
        if selected_job:
            job_id = selected_job.id
            job_name = selected_job.name
            job_status = selected_job.status

        has_selection = logged_in and jobs_ok and bool(job_name) and job_id != ""

        # Selected job context box
        box = layout.box()
        box.enabled = has_selection

        # Job name header with status icon and browser button
        header = box.row(align=True)
        if has_selection:
            status_icon_id = get_icon_id(job_status.upper())
            if status_icon_id:
                header.label(text=job_name, icon_value=status_icon_id)
            else:
                header.label(text=job_name, icon=get_fallback_icon(job_status))
        else:
            header.label(text="No job selected", icon="BLANK1")

        op = header.operator(
            "superluminal.open_browser", text="", icon="URL"
        )
        op.job_id = job_id
        op.project_id = prefs.project_id

        # Download section inside the box
        box.prop(props, "download_path", text="Download path")

        op2 = box.operator(
            "superluminal.download_job", text="Download job output", icon="IMPORT"
        )
        op2.job_id = job_id
        op2.job_name = job_name
        box.operator("superluminal.open_downloaded_frame", text="Open Downloaded Frame…", icon="IMAGE_DATA")


classes = (
    SUPERLUMINAL_OT_RefreshProjectScan,
    ToggleAddonSelectionOperator,
    SUPERLUMINAL_PG_AddonItem,
    SUPERLUMINAL_UL_addon_items,
    SUPERLUMINAL_PT_RenderPanel,
    SUPERLUMINAL_PT_UploadSettings,
    SUPERLUMINAL_PT_IncludeAddons,
    SUPERLUMINAL_PT_RenderNode,
    SUPERLUMINAL_PT_RenderNode_Experimental,
    SUPERLUMINAL_PT_Jobs,
)


def register():
    from bpy.utils import register_class

    for cls in classes:
        register_class(cls)

    # UI-only cache for the scrollable list (don’t save into .blend)
    bpy.types.WindowManager.superluminal_ui_addons = bpy.props.CollectionProperty(
        type=SUPERLUMINAL_PG_AddonItem,
        options={"SKIP_SAVE"},
    )
    bpy.types.WindowManager.superluminal_ui_addons_index = bpy.props.IntProperty(
        default=0,
        options={"SKIP_SAVE"},
    )
    bpy.types.WindowManager.superluminal_handoff_input = bpy.props.StringProperty(
        name="Handoff Reference",
        description="Paste a Sulu handoff token, JSON payload, or manual Job ID",
        default="",
        options={"SKIP_SAVE"},
    )


def unregister():
    _project_scan_cache["blend_path"] = None
    _project_scan_cache["summary"] = None

    # Remove WM properties first
    if hasattr(bpy.types.WindowManager, "superluminal_handoff_input"):
        del bpy.types.WindowManager.superluminal_handoff_input
    if hasattr(bpy.types.WindowManager, "superluminal_ui_addons"):
        del bpy.types.WindowManager.superluminal_ui_addons
    if hasattr(bpy.types.WindowManager, "superluminal_ui_addons_index"):
        del bpy.types.WindowManager.superluminal_ui_addons_index

    from bpy.utils import unregister_class

    for cls in reversed(classes):
        unregister_class(cls)
