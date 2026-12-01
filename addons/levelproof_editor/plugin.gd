@tool
extends EditorPlugin

var dock: EditorDock
var contract_path: LineEdit
var check_button: Button
var status: Label
var details: TextEdit
var worker: Thread
var checked_scene: String = ""
var overlay: Dictionary = {}

func _enter_tree() -> void:
	dock = EditorDock.new()
	dock.name = "LevelProof"
	dock.title = "LevelProof"
	dock.default_slot = EditorDock.DOCK_SLOT_RIGHT_UL
	var layout := VBoxContainer.new()
	dock.add_child(layout)
	contract_path = LineEdit.new()
	contract_path.placeholder_text = "res://关卡.contract.json"
	contract_path.tooltip_text = "留空时读取当前场景旁的同名 .contract.json"
	layout.add_child(contract_path)
	check_button = Button.new()
	check_button.text = "LevelProof 验证"
	check_button.pressed.connect(_check)
	layout.add_child(check_button)
	status = Label.new()
	status.text = "保存场景后开始验证"
	layout.add_child(status)
	details = TextEdit.new()
	details.editable = false
	details.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	details.custom_minimum_size = Vector2(250, 180)
	details.size_flags_vertical = Control.SIZE_EXPAND_FILL
	layout.add_child(details)
	add_dock(dock)
	scene_changed.connect(_clear_walks)
	set_process(true)

func _exit_tree() -> void:
	if worker != null and worker.is_started():
		worker.wait_to_finish()
	remove_dock(dock)
	dock.queue_free()

func _clear_walks(_scene: Node) -> void:
	overlay.clear()
	update_overlays()

func _check() -> void:
	var edited := EditorInterface.get_edited_scene_root()
	if edited == null or edited.scene_file_path.is_empty():
		status.text = "请先保存一个场景"
		return
	var root := OS.get_environment("LEVELPROOF_ROOT")
	if root.is_empty():
		status.text = "缺少 LEVELPROOF_ROOT"
		return
	var python := OS.get_environment("LEVELPROOF_PYTHON")
	if python.is_empty():
		python = "python"
	checked_scene = edited.scene_file_path
	var contract := contract_path.text.strip_edges()
	if contract.is_empty():
		contract = checked_scene.get_basename() + ".contract.json"
	check_button.disabled = true
	overlay.clear()
	update_overlays()
	status.text = "正在验证当前场景…"
	worker = Thread.new()
	var arguments := PackedStringArray([root.path_join("addons/levelproof_editor/check.py"),
		ProjectSettings.globalize_path("res://"), checked_scene, contract])
	if worker.start(_run.bind(python, arguments)) != OK:
		worker = null
		check_button.disabled = false
		status.text = "无法启动验证"

func _run(python: String, arguments: PackedStringArray) -> Dictionary:
	var output: Array = []
	var exit := OS.execute(python, arguments, output, false, false)
	if exit != 0 or output.is_empty():
		return {"status": "验证进程失败"}
	var parsed: Variant = JSON.parse_string(output[0])
	return parsed if parsed is Dictionary else {"status": "验证输出格式错误"}

func _process(_delta: float) -> void:
	if worker == null or worker.is_alive():
		return
	var result: Dictionary = worker.wait_to_finish()
	worker = null
	check_button.disabled = false
	status.text = str(result.get("status", "UNKNOWN"))
	var lines: PackedStringArray = []
	if result.has("diagnostic"):
		lines.append(str(result["diagnostic"]))
	for failure in result.get("failures", []):
		lines.append(str(failure))
	var diff: Array = result.get("diff", [])
	if not diff.is_empty():
		lines.append("待审补丁")
		for item in diff:
			lines.append(JSON.stringify(item))
	details.text = "\n".join(lines)
	overlay = result
	update_overlays()

func _forward_canvas_draw_over_viewport(surface: Control) -> void:
	var edited := EditorInterface.get_edited_scene_root() as Node2D
	if edited == null or edited.scene_file_path != checked_scene:
		return
	var transform := edited.get_global_transform_with_canvas()
	var origin: Vector2 = edited.get_meta("lp_overlay_origin", Vector2(55, 112))
	var spacing: float = edited.get_meta("lp_overlay_tile_size", 56.0)
	for walk in overlay.get("walks", []):
		var points := PackedVector2Array()
		var color := Color("#fd6871") if walk.kind == "counterexample" else Color("#51e4ab")
		for cell in walk.cells:
			points.append(transform * (origin + (Vector2(cell[0], cell[1]) + Vector2.ONE * 0.5) * spacing))
		if points.size() > 1:
			surface.draw_polyline(points, color, 4.0, true)
		if not points.is_empty():
			surface.draw_circle(points[-1], 5.0, color, true, -1, true)

