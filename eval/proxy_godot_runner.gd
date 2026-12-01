extends SceneTree

func _initialize() -> void:
	call_deferred("explore")

func explore() -> void:
	var args := OS.get_cmdline_user_args()
	var game: Node = load(args[0]).instantiate()
	root.add_child(game)
	var limit := int(args[2])
	var rng := RandomNumberGenerator.new()
	rng.seed = int(args[3])
	var wins := []
	var actions := ["N", "S", "W", "E"]
	var total := 0
	var start := Time.get_ticks_usec()
	while total < limit:
		game.reset()
		var steps := [game.snapshot(0).pos]
		var route := []
		var previous := -1
		var duration := rng.randi_range(10, 36)
		for step in range(duration):
			if total >= limit:
				break
			var direction := rng.randi_range(0, 3)
			if previous >= 0 and rng.randf() < 0.62:
				direction = previous
			game.move_player(actions[direction])
			total += 1
			route.append(actions[direction])
			var observation: Dictionary = game.snapshot(step + 1)
			steps.append(observation.pos)
			previous = direction if observation.blocked_reason == null or observation.blocked_reason == "" else -1
			if observation.goal_reached:
				wins.append({"positions": steps, "actions": route, "attempted_moves": total,
					"elapsed_ms": (Time.get_ticks_usec() - start) / 1000.0})
				break
			if observation.energy <= 0:
				break
	var target := FileAccess.open(args[1], FileAccess.WRITE)
	target.store_string(JSON.stringify({"winning_traces": wins, "attempted_moves": total,
		"elapsed_ms": (Time.get_ticks_usec() - start) / 1000.0}))
	target.close()
	quit()
