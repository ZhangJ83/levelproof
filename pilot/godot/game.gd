extends Node2D

const DIRECTIONS := {"N": Vector2i.UP, "S": Vector2i.DOWN, "W": Vector2i.LEFT, "E": Vector2i.RIGHT}
const NEXT_LEVEL := {"amber": "sluice", "sluice": "lockgate", "lockgate": "crosswind", "crosswind": "vault"}
const TILE_SIZE := 56
const ORIGIN := Vector2(55, 112)

var rules: Dictionary
var tiles := {}
var entities := {}
var zones := {}
var player := Vector2i.ZERO
var energy := 0
var moves := 0
var keys: Array[String] = []
var pickups: Array[String] = []
var opened_doors: Array[String] = []
var triggers_fired: Array[String] = []
var won := false
var error: Variant = null
var title := ""

func _ready() -> void:
	var text := FileAccess.get_file_as_string(String(get_meta("lp_rules")))
	rules = JSON.parse_string(text)
	title = rules["name"]
	for marker in get_children():
		var at := Vector2i(marker.get_meta("lp_x"), marker.get_meta("lp_y"))
		match String(marker.get_meta("lp_group")):
			"lp_tile":
				tiles[at] = {"type": marker.get_meta("lp_type"), "cost": marker.get_meta("lp_cost", -1), "dir": marker.get_meta("lp_dir", "")}
			"lp_entity":
				entities[at] = {"id": marker.get_meta("lp_id"), "type": marker.get_meta("lp_type"), "amount": marker.get_meta("lp_amount", 0), "key": marker.get_meta("lp_key", "")}
			"lp_zone":
				if not zones.has(at):
					zones[at] = []
				var zone_name := str(marker.get_meta("lp_zone"))
				if not zones[at].has(zone_name):
					zones[at].append(zone_name)
	reset()

func reset() -> void:
	var spawn: Array = rules["rules"]["start"]
	player = Vector2i(spawn[0], spawn[1])
	energy = mini(rules["rules"]["initial_energy"], rules["rules"]["max_energy"])
	keys.clear()
	pickups.clear()
	opened_doors.clear()
	moves = 0
	error = null
	triggers_fired.clear()
	collect()
	track_zones()
	check_goal()
	queue_redraw()

func check_goal() -> void:
	var goal: Array = rules["rules"]["goal"]
	won = player == Vector2i(goal[0], goal[1])
	if won:
		triggers_fired.append("goal_reached")

func track_zones() -> void:
	var names: Array = zones.get(player, []).duplicate()
	names.sort()
	for zone in names:
		triggers_fired.append("enter:" + str(zone))

func collect() -> void:
	var entity: Dictionary = entities.get(player, {})
	match entity.get("type", ""):
		"key":
			if not keys.has(entity["key"]):
				keys.append(entity["key"])
				keys.sort()
				triggers_fired.append("key:" + entity["key"])
		"energy_pack":
			if not pickups.has(entity["id"]):
				pickups.append(entity["id"])
				pickups.sort()
				energy = mini(rules["rules"]["max_energy"], energy + int(entity["amount"]))
				triggers_fired.append("pickup:" + entity["id"])
		"door":
			if not opened_doors.has(entity["id"]):
				opened_doors.append(entity["id"])
				opened_doors.sort()
				triggers_fired.append("door:" + entity["id"])

func move_player(action: String) -> void:
	error = null
	triggers_fired.clear()
	if won or moves >= rules["rules"]["max_steps"]:
		error = "goal_reached" if won else "step_limit"
		return
	var next := player + Vector2i(DIRECTIONS[action])
	var tile: Dictionary = tiles.get(next, {})
	var entity: Dictionary = entities.get(next, {})
	if not Rect2i(0, 0, rules["width"], rules["height"]).has_point(next):
		error = "out_of_bounds"
	elif tile.get("type") == "wall":
		error = "wall"
	elif tile.get("type") == "one_way" and tile["dir"] != action:
		error = "one_way_blocked(allow=%s)" % tile["dir"]
	elif entity.get("type") == "door" and not keys.has(entity["key"]):
		error = "locked_door(need_key=%s)" % entity["key"]
	else:
		var configured_cost: int = tile.get("cost", -1)
		var cost: int = configured_cost if configured_cost >= 0 else rules["rules"]["base_move_cost"]
		if energy < cost:
			error = "insufficient_energy(have=%d,need=%d,at=(%d,%d))" % [energy, cost, next.x, next.y]
		else:
			energy -= cost
			triggers_fired.append("tile_cost:%d" % cost)
			moves += 1
			player = next
			collect()
			track_zones()
			check_goal()
	queue_redraw()

func snapshot(step: int, action: Variant = null) -> Dictionary:
	return {"step": step, "action": action, "pos": [player.x, player.y], "energy": energy,
		"keys": keys.duplicate(), "pickups": pickups.duplicate(), "opened_doors": opened_doors.duplicate(),
		"goal_reached": won, "blocked_reason": error, "triggers_fired": triggers_fired.duplicate()}

func _unhandled_key_input(event: InputEvent) -> void:
	if not event.pressed or event.echo:
		return
	match event.keycode:
		KEY_UP, KEY_W: move_player("N")
		KEY_DOWN, KEY_S: move_player("S")
		KEY_LEFT, KEY_A: move_player("W")
		KEY_RIGHT, KEY_D: move_player("E")
		KEY_R: reset()
		KEY_ENTER:
			if won and NEXT_LEVEL.has(rules["level_id"]):
				get_tree().change_scene_to_file("res://levels/%s.tscn" % NEXT_LEVEL[rules["level_id"]])

func _draw() -> void:
	if rules.is_empty():
		return
	var font := ThemeDB.fallback_font
	draw_string(font, Vector2(55, 50), title, HORIZONTAL_ALIGNMENT_LEFT, -1, 30, Color("#e9f3fc"))
	var hud := "Energy %d  /  %d moves  /  Keys: %s" % [energy, moves, ", ".join(keys)]
	draw_string(font, Vector2(55, 82), hud, HORIZONTAL_ALIGNMENT_LEFT, -1, 19, Color("#a9c5da"))
	var goal: Array = rules["rules"]["goal"]
	for y in range(rules["height"]):
		for x in range(rules["width"]):
			var point := Vector2i(x, y)
			var rect := Rect2(ORIGIN + Vector2(point) * TILE_SIZE, Vector2.ONE * (TILE_SIZE - 5))
			var type: String = tiles.get(point, {}).get("type", "floor")
			var color := Color("#264154") if zones.has(point) else Color("#1a2d3c")
			if type == "wall":
				color = Color("#0d1820")
			elif type == "one_way":
				color = Color("#5a456b")
			elif type == "swamp" or type == "bridge":
				color = Color("#645231")
			if point == Vector2i(goal[0], goal[1]):
				color = Color("#2b7663")
			draw_style_box(tile_style(color), rect)
			var entity: Dictionary = entities.get(point, {})
			var glyph: String = tiles.get(point, {}).get("dir", "")
			match entity.get("type", ""):
				"key": glyph = "K" if not keys.has(entity["key"]) else glyph
				"door": glyph = "o" if opened_doors.has(entity["id"]) else "D"
				"energy_pack": glyph = "+%d" % entity["amount"] if not pickups.has(entity["id"]) else glyph
			if not glyph.is_empty():
				draw_string(font, rect.position + Vector2(12, 31), glyph, HORIZONTAL_ALIGNMENT_LEFT, -1, 20, Color("#ffdf92"))
			if point == player:
				draw_circle(rect.get_center(), 13, Color("#7fe8f0"))
	var footer := "Move: WASD / arrows    Restart: R"
	if won:
		footer = "Chamber cleared. Enter for next level." if NEXT_LEVEL.has(rules["level_id"]) else "Relay complete."
	elif error != null:
		footer += "    " + String(error).get_slice("(", 0)
	draw_string(font, Vector2(55, 620), footer, HORIZONTAL_ALIGNMENT_LEFT, -1, 17, Color("#a9c5da"))

func tile_style(color: Color) -> StyleBoxFlat:
	var style := StyleBoxFlat.new()
	style.bg_color = color
	style.set_corner_radius_all(5)
	return style
