"""Select a finished local file explicitly and open it in a separate Image Editor."""

from functools import partial
from itertools import count
from queue import SimpleQueue
from threading import Event, Thread
from typing import NamedTuple

import bpy

from ...environment import profile_for_environment
from ...storage import Storage
from ...utils.prefs import get_prefs
from .local_outputs import (
    MAX_ENTRIES,
    LocalOutputError,
    job_directory,
    list_outputs,
    still_unchanged,
    verify_output,
)


class _Target(NamedTuple):
    environment: str
    generation: int
    scene: int
    project: str
    organization: str
    job: str
    directory: str


def _selected(context):
    prefs = get_prefs()
    if not prefs or not 0 <= prefs.active_job_index < len(prefs.jobs):
        return None
    job = prefs.jobs[prefs.active_job_index]
    project = next((p for p in Storage.data.get("projects", []) if p.get("id") == prefs.project_id), None)
    try:
        environment, generation, token, _ = Storage.auth_context()
    except RuntimeError:
        return None
    if not project or not job.id or not job.name or not token:
        return None
    folder = context.scene.superluminal_settings.download_path
    if not folder or (folder.startswith("//") and not bpy.data.is_saved):
        raise LocalOutputError("no_folder")
    directory = job_directory(bpy.path.abspath(folder), job.name, job.id)
    return _Target(environment, generation, context.scene.as_pointer(), prefs.project_id,
                   project.get("organization_id") or "", job.id, directory)


_MESSAGES = {
    "wrong_format": "This folder has no matching download record. Check the download path.",
    "no_folder": "Download the job first or check its download path.",
    "other_job": "This folder belongs to another job. Check the download path.",
    "not_ready": "Wait for the download to finish, or resume it first.",
    "corrupt_receipts": "The download record is damaged. Download to a new folder.",
    "too_many": "This folder is too large to browse. Choose a smaller download.",
    "too_large": "This image exceeds the size limit for verification.",
    "changed": "The selection or file changed. Choose the frame again.",
    "empty": "No completed images in this folder.",
    "decode": "Blender could not open that image.",
}


def _read(work, done):
    # No Blender objects or session tokens cross the thread boundary.
    try:
        done.put((work(), None))
    except LocalOutputError as exc:
        done.put((None, exc.code))
    except Exception:
        done.put((None, "unavailable"))


class _LocalRead:
    def _fail(self, code):
        self.report({"WARNING"}, _MESSAGES.get(code, "Cannot read this download. Check the selected job and folder."))
        return {"CANCELLED"}

    def _start(self, context, work):
        wm = context.window_manager
        self._done = SimpleQueue()
        self._timer = wm.event_timer_add(0.05, window=context.window)
        try:
            Thread(target=_read, args=(work, self._done), daemon=True).start()
        except RuntimeError:
            self.cancel(context)
            return self._fail("unavailable")
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        if getattr(self, "_timer", None):
            self._stop.set()
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

    def modal(self, context, event):
        if event.type == "ESC":
            self.cancel(context)
            return {"CANCELLED"}
        if event.type != "TIMER" or self._done.empty():
            return {"PASS_THROUGH"}
        self.cancel(context)
        result, error = self._done.get_nowait()
        if error:
            return self._fail(error)
        try:
            if _selected(context) != self._target:
                return self._fail("changed")
            return self._finish(context, result)
        except LocalOutputError as exc:
            return self._fail(exc.code)


# Blender copies the RNA operator properties for a search popup. It does
# not copy Python attributes. Keep the enum strings alive until selection
# and reject callbacks from any earlier popup.
_requests = count()
_choices = None


class SUPERLUMINAL_OT_OpenDownloadedFrame(_LocalRead, bpy.types.Operator):
    bl_idname = "superluminal.open_downloaded_frame"
    bl_label = "Open Downloaded Frame"
    bl_description = "Search images in the selected download folder and open one in a new Image Editor"

    def execute(self, context):
        try:
            target = _selected(context)
        except LocalOutputError as exc:
            return self._fail(exc.code)
        if target is None:
            return self._fail("identity_required")
        global _choices
        _choices = None
        self._target = target
        self._stop = Event()
        return self._start(context, partial(list_outputs, target.directory, organization_id=target.organization,
                                            job_id=target.job, limit=MAX_ENTRIES, should_stop=self._stop.is_set))

    def _finish(self, context, listing):
        global _choices
        if profile_for_environment(self._target.environment).render_coordinator != bool(listing.job):
            return self._fail("wrong_format")
        if not listing.outputs:
            return self._fail("empty")
        note = "Verify before opening" if listing.job else "Local file. Jobs with the same name can share this folder."
        items = [(str(i), item.label, note) for i, item in enumerate(listing.outputs)]
        request = str(next(_requests))
        _choices = request, self._target, listing, items
        bpy.ops.superluminal.pick_downloaded_frame("INVOKE_DEFAULT", request=request)
        return {"FINISHED"}


def _items(props, context):
    if _choices and props.request == _choices[0]:
        return _choices[3]
    return []


class SUPERLUMINAL_OT_PickDownloadedFrame(_LocalRead, bpy.types.Operator):
    bl_idname = "superluminal.pick_downloaded_frame"
    bl_label = "Choose a Local Image"
    bl_property = "choice"
    bl_options = {"INTERNAL"}

    request: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    choice: bpy.props.EnumProperty(items=_items, options={"SKIP_SAVE"})

    def cancel(self, context):
        global _choices
        if _choices and self.request == _choices[0]:
            _choices = None
        super().cancel(context)

    def invoke(self, context, event):
        if not _items(self, context):
            return {"CANCELLED"}
        # Blender copies the properties into a new operator for the
        # selection. The calling operator owns no modal handler.
        context.window_manager.invoke_search_popup(self)
        return {"FINISHED"}

    def execute(self, context):
        global _choices
        if not _choices or self.request != _choices[0]:
            return self._fail("changed")
        _, self._target, listing, _ = _choices
        try:
            if _selected(context) != self._target:
                return self._fail("changed")
            self._output = listing.outputs[int(self.choice)]
        except (IndexError, ValueError, LocalOutputError):
            return self._fail("changed")
        finally:
            _choices = None
        self._stop = Event()
        return self._start(context, partial(verify_output, self._target.directory, listing, self._output,
                                            should_stop=self._stop.is_set))

    def _finish(self, context, path):
        if not still_unchanged(path, self._output):
            return self._fail("changed")
        try:
            image = bpy.data.images.load(path, check_existing=False)
        except RuntimeError:
            return self._fail("decode")
        before = {w.as_pointer() for w in context.window_manager.windows}
        try:
            if not still_unchanged(path, self._output):
                return self._fail("changed")
            if not all(image.size):
                return self._fail("decode")
            bpy.ops.wm.window_new()
            created = [w for w in context.window_manager.windows if w.as_pointer() not in before]
            if len(created) != 1:
                return self._fail("unavailable")
            area = max(created[0].screen.areas, key=lambda a: a.width * a.height)
            area.type = "IMAGE_EDITOR"
            area.spaces.active.image = image
            return {"FINISHED"}
        except RuntimeError:
            return self._fail("decode")
        finally:
            if not image.users:
                bpy.data.images.remove(image)
