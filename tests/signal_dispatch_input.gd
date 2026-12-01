extends SceneTree

func _initialize() -> void:
	call_deferred("exercise")

func send(key: Key) -> void:
	var event := InputEventKey.new()
	event.keycode = key
	event.pressed = true
	root.push_input(event)

func exercise() -> void:
	var packed: PackedScene = load("res://levels/dispatch.tscn")
	var station := packed.instantiate()
	root.add_child(station)
	await process_frame
	for _turn in range(6):
		send(KEY_RIGHT)
	var queued: int = station.orders.size()
	var before: Dictionary = station.snapshot(0)
	if queued != 6 or before["pos"] != [1, 3] or before["goal_reached"]:
		printerr("Planned orders affected state before dispatch")
		quit(1)
		return
	var capture_dir := ""
	for option in OS.get_cmdline_user_args():
		if option.begins_with("--queue-screenshots="):
			capture_dir = option.trim_prefix("--queue-screenshots=")
	if not capture_dir.is_empty():
		DirAccess.make_dir_recursive_absolute(capture_dir)
		await RenderingServer.frame_post_draw
		if root.get_texture().get_image().save_png(capture_dir.path_join("planned.png")) != OK:
			quit(2)
			return
	send(KEY_SPACE)
	var after: Dictionary = station.snapshot(6)
	if not after["goal_reached"] or after["pos"] != [7, 3] or not station.orders.is_empty():
		printerr("Dispatch failed to play the planned route")
		quit(1)
		return
	if not capture_dir.is_empty():
		await RenderingServer.frame_post_draw
		if root.get_texture().get_image().save_png(capture_dir.path_join("delivered.png")) != OK:
			quit(2)
			return
	print(JSON.stringify({"queued_moves": queued, "before": before, "after": after}))
	quit(0)


