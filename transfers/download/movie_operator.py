"""Make a movie from local frames without opening a project or starting a job."""

import os
from queue import SimpleQueue
from threading import Event, Thread

import bpy

from ...utils.local_movie import LocalMovieError, encode_movie, numbered_sequence


class SUPERLUMINAL_OT_CreateLocalMovie(bpy.types.Operator):
    """Choose local PNGs and review their playback order before creating an MP4"""

    bl_idname = "superluminal.create_local_movie"
    bl_label = "Create MP4"

    directory: bpy.props.StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    filter_glob: bpy.props.StringProperty(default="*.png", options={"HIDDEN"})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if not 2 <= len(self.files) <= 20_000:
            self.report({"WARNING"}, "Select 2 to 20,000 local PNGs together.")
            return {"CANCELLED"}
        result = bpy.ops.superluminal.confirm_local_movie(
            "INVOKE_DEFAULT", directory=self.directory, files=[{"name": f.name} for f in self.files]
        )
        return {"FINISHED"} if "RUNNING_MODAL" in result else {"CANCELLED"}


def _encode(options, done):
    try:
        encode_movie(**options)
    except LocalMovieError as exc:
        done.put(str(exc))
    except Exception:
        done.put("Could not create the movie.")
    else:
        done.put(None)


class SUPERLUMINAL_OT_ConfirmLocalMovie(bpy.types.Operator):
    """Review the playback order and write a new file beside the source frames"""

    bl_idname = "superluminal.confirm_local_movie"
    bl_label = "Create MP4 from Local Frames"
    bl_options = {"INTERNAL"}

    directory: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    movie_name: bpy.props.StringProperty(name="Movie name", default="Preview.mp4", options={"SKIP_SAVE"})
    playback_order: bpy.props.EnumProperty(
        name="Order",
        items=(("BROWSER", "File Browser", "Keep the order in the File Browser"),
               ("NUMBER", "Frame Number", "Sort by the final number, treating a minus sign as negative")),
        options={"SKIP_SAVE"},
    )

    def invoke(self, context, event):
        self._names = tuple(file.name for file in self.files)
        if not 2 <= len(self._names) <= 20_000 or any(
            os.path.basename(n) != n or not n.lower().endswith(".png") for n in self._names
        ):
            self.report({"WARNING"}, "Select only local PNG frames in one folder.")
            return {"CANCELLED"}
        self._numbered = numbered_sequence(self._names)
        self._offer_order = bool(self._numbered and self._numbered != self._names)
        render = context.scene.render
        self._rate = render.fps, render.fps_base
        return context.window_manager.invoke_props_dialog(self, width=440, confirm_text="Create MP4")

    def _order(self):
        return self._numbered if self._offer_order and self.playback_order == "NUMBER" else self._names

    def draw(self, context):
        layout = self.layout
        layout.use_property_decorate = False
        layout.prop(self, "movie_name")
        layout.label(text=self.directory, icon="FILE_FOLDER")
        if self._offer_order:
            layout.prop(self, "playback_order", expand=True)
        frames = self._order()
        layout.label(text=f"{len(frames):,} PNGs at {self._rate[0] / self._rate[1]:.3f} fps")
        box = layout.box()
        for name in frames[:5]:
            box.label(text=name)
        if len(frames) > 6:
            box.label(text=f"… {len(frames) - 6:,} more …")
        if len(frames) > 5:
            box.label(text=frames[-1])
        layout.label(text="Only selected frames. Existing files are kept.")

    def execute(self, context):
        name = self.movie_name.strip()
        if not getattr(self, "_names", None) or not name or name.startswith(".") or any(c in name for c in "/\\:"):
            self.report({"WARNING"}, "Choose a new movie name without a folder path.")
            return {"CANCELLED"}
        if not name.lower().endswith(".mp4"):
            name += ".mp4"
        self._stop = Event()
        self._done = SimpleQueue()
        self._name = name
        options = dict(
            blender=bpy.app.binary_path,
            files=[os.path.join(self.directory, fn) for fn in self._order()],
            output=os.path.join(self.directory, name),
            fps=self._rate[0], fps_base=self._rate[1], should_stop=self._stop.is_set,
        )
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.1, window=context.window)
        try:
            Thread(target=_encode, args=(options, self._done), daemon=True).start()
        except RuntimeError:
            self.cancel(context)
            self.report({"ERROR"}, "Could not start the movie encoder.")
            return {"CANCELLED"}
        wm.modal_handler_add(self)
        self._workspace = context.workspace
        self._workspace.status_text_set(f"Creating {name} from {len(self._names):,} frames. Esc to cancel.")
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        if getattr(self, "_timer", None):
            self._stop.set()
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
            if getattr(self, "_workspace", None):
                self._workspace.status_text_set(None)

    def modal(self, context, event):
        if event.type == "ESC" and event.value == "PRESS":
            self._stop.set()
            return {"RUNNING_MODAL"}
        if event.type != "TIMER" or self._done.empty():
            return {"PASS_THROUGH"}
        self.cancel(context)
        error = self._done.get_nowait()
        if error:
            self.report({"WARNING"}, error)
            return {"CANCELLED"}
        self.report({"INFO"}, f"Created {self._name} beside the selected frames.")
        return {"FINISHED"}


def draw_movie_command(self, context):
    self.layout.separator()
    self.layout.operator_context = "INVOKE_DEFAULT"
    self.layout.operator("superluminal.create_local_movie", text="Create MP4 from Local Frames…", icon="FILE_MOVIE")
