extends SceneTree

func _initialize() -> void:
	call_deferred("run_replay")

func fail(message: String) -> void:
	printerr(message)
	quit(2)

func screenshot(directory: String, name: String) -> void:
	await RenderingServer.frame_post_draw
	var pixels := root.get_texture().get_image()
	if pixels == null or pixels.is_empty() or pixels.save_png(directory.path_join(name)) != OK:
		printerr("Could not write requested capture: " + name)

func run_replay() -> void:
	var options := {}
	for arg in OS.get_cmdline_user_args():
		var parts := arg.split("=", true, 1)
		if parts.size() == 2:
			options[parts[0]] = parts[1]
	if not options.has("--lp-repro") or not options.has("--lp-trace-out"):
		fail("Expected --lp-repro=<request.json> and --lp-trace-out=<trace.jsonl>")
		return
	var request: Variant = JSON.parse_string(FileAccess.get_file_as_string(options["--lp-repro"]))
	if not request is Dictionary:
		fail("Malformed replay request")
		return
	var packed: PackedScene = load(request["scene"])
	if packed == null:
		fail("Scene could not be loaded")
		return
	var game := packed.instantiate()
	root.add_child(game)
	if game.rules.get("level_id") != request["level_id"]:
		fail("Scene level_id differs from replay request")
		return
	var capture_dir: String = options.get("--lp-screenshots", "")
	if not capture_dir.is_empty():
		if DisplayServer.get_name() == "headless":
			fail("Screenshot capture requires a rendered Godot run")
			return
		if DirAccess.make_dir_recursive_absolute(capture_dir) != OK:
			fail("Cannot create screenshot directory")
			return
		await screenshot(capture_dir, "initial.png")
	var destination := FileAccess.open(options["--lp-trace-out"], FileAccess.WRITE)
	if destination == null:
		fail("Trace cannot be opened")
		return
	destination.store_line(JSON.stringify(game.snapshot(0)))
	var step := 0
	for action in request["actions"]:
		step += 1
		game.move_player(action)
		await process_frame
		destination.store_line(JSON.stringify(game.snapshot(step, action)))
	destination.close()
	if not capture_dir.is_empty():
		await screenshot(capture_dir, "final.png")
	quit(0)
