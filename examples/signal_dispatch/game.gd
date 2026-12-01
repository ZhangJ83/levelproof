extends Node2D

const VECTORS := {"N": Vector2i.UP, "S": Vector2i.DOWN, "W": Vector2i.LEFT, "E": Vector2i.RIGHT}
const INPUTS := {KEY_UP: "N", KEY_W: "N", KEY_DOWN: "S", KEY_S: "S", KEY_LEFT: "W", KEY_A: "W", KEY_RIGHT: "E", KEY_D: "E"}
const BOARD := Vector2(60, 170)
const CELL := 61.0
const INK := Color("#163041")
const SIGNAL := Color("#bf582c")

var rules: Dictionary
var terrain := {}
var cargo := {}
var checkpoint := {}
var position_in_grid := Vector2i.ZERO
var battery := 0
var turns := 0
var orders: Array[String] = []
var keys: Array[String] = []
var pickups: Array[String] = []
var opened: Array[String] = []
var triggers_fired: Array[String] = []
var delivered := false
var blocked: Variant = null

func _ready() -> void:
	var object: Variant = JSON.parse_string(FileAccess.get_file_as_string(str(get_meta("lp_rules"))))
	rules = object
	for item in get_children():
		var cell := Vector2i(item.get_meta("lp_x"), item.get_meta("lp_y"))
		match str(item.get_meta("lp_group")):
			"lp_tile":
				terrain[cell] = [item.get_meta("lp_type"), item.get_meta("lp_cost", -1), item.get_meta("lp_dir", "")]
			"lp_entity":
				cargo[cell] = [item.get_meta("lp_id"), item.get_meta("lp_type"), item.get_meta("lp_amount", 0), item.get_meta("lp_key", "")]
			"lp_zone":
				if not checkpoint.has(cell):
					checkpoint[cell] = []
				var zone_name := str(item.get_meta("lp_zone"))
				if not checkpoint[cell].has(zone_name):
					checkpoint[cell].append(zone_name)
	reset_dispatch()

func reset_dispatch() -> void:
	var start: Array = rules["rules"]["start"]
	position_in_grid = Vector2i(start[0], start[1])
	battery = mini(rules["rules"]["initial_energy"], rules["rules"]["max_energy"])
	turns = 0
	orders.clear()
	keys.clear()
	pickups.clear()
	opened.clear()
	blocked = null
	triggers_fired.clear()
	complete_arrival()

func complete_arrival() -> void:
	if cargo.has(position_in_grid):
		var object: Array = cargo[position_in_grid]
		var identity: String = object[0]
		var access_code: String = object[3]
		match object[1]:
			"key":
				if not keys.has(access_code):
					keys.append(access_code)
					keys.sort()
					triggers_fired.append("key:" + access_code)
			"energy_pack":
				if not pickups.has(identity):
					pickups.append(identity)
					pickups.sort()
					battery = mini(rules["rules"]["max_energy"], battery + int(object[2]))
					triggers_fired.append("pickup:" + identity)
			"door":
				if not opened.has(identity):
					opened.append(identity)
					opened.sort()
					triggers_fired.append("door:" + identity)
	var names: Array = checkpoint.get(position_in_grid, []).duplicate()
	names.sort()
	for zone in names:
		triggers_fired.append("enter:" + str(zone))
	var goal: Array = rules["rules"]["goal"]
	delivered = position_in_grid == Vector2i(goal[0], goal[1])
	if delivered:
		triggers_fired.append("goal_reached")
	queue_redraw()

func move_player(action: String) -> void:
	blocked = null
	triggers_fired.clear()
	if delivered or turns >= rules["rules"]["max_steps"]:
		blocked = "goal_reached" if delivered else "step_limit"
		return
	var target := position_in_grid + Vector2i(VECTORS[action])
	var tile: Array = terrain.get(target, ["floor", -1, ""])
	var object: Array = cargo.get(target, ["", "", 0, ""])
	var bounds := Rect2i(0, 0, rules["width"], rules["height"])
	var cost: int = tile[1] if tile[1] >= 0 else rules["rules"]["base_move_cost"]
	if not bounds.has_point(target):
		blocked = "out_of_bounds"
	elif tile[0] == "wall":
		blocked = "wall"
	elif tile[0] == "one_way" and tile[2] != action:
		blocked = "one_way_blocked(allow=%s)" % tile[2]
	elif object[1] == "door" and not keys.has(object[3]):
		blocked = "locked_door(need_key=%s)" % object[3]
	elif battery < cost:
		blocked = "insufficient_energy(have=%d,need=%d,at=(%d,%d))" % [battery, cost, target.x, target.y]
	else:
		battery -= cost
		triggers_fired.append("tile_cost:%d" % cost)
		turns += 1
		position_in_grid = target
		complete_arrival()
	queue_redraw()

func snapshot(step: int, action: Variant = null) -> Dictionary:
	return {"step": step, "action": action, "pos": [position_in_grid.x, position_in_grid.y],
		"energy": battery, "keys": keys.duplicate(), "pickups": pickups.duplicate(),
		"opened_doors": opened.duplicate(), "goal_reached": delivered, "blocked_reason": blocked, "triggers_fired": triggers_fired.duplicate()}

func _unhandled_key_input(event: InputEvent) -> void:
	if not event.pressed or event.echo:
		return
	if event.keycode == KEY_R:
		reset_dispatch()
	elif event.keycode == KEY_BACKSPACE and not orders.is_empty():
		orders.pop_back()
	elif event.keycode == KEY_SPACE:
		for action in orders:
			move_player(action)
			if blocked != null or delivered:
				break
		orders.clear()
	elif not delivered and INPUTS.has(event.keycode) and orders.size() < rules["rules"]["max_steps"] - turns:
		orders.append(INPUTS[event.keycode])
	queue_redraw()

func center(cell: Vector2i) -> Vector2:
	return BOARD + Vector2(cell) * CELL + Vector2.ONE * CELL * 0.5

func _draw() -> void:
	if rules.is_empty():
		return
	var font := ThemeDB.fallback_font
	draw_string(font, Vector2(60, 56), "SIGNAL DISPATCH", HORIZONTAL_ALIGNMENT_LEFT, -1, 33, INK)
	draw_string(font, Vector2(60, 89), "YARD 04   /   ROUTE PLANNING", HORIZONTAL_ALIGNMENT_LEFT, -1, 16, SIGNAL)
	draw_line(Vector2(60, 116), Vector2(800, 116), Color("#c6ab88"), 2)
	var goal_values: Array = rules["rules"]["goal"]
	var goal := Vector2i(goal_values[0], goal_values[1])
	for y in range(rules["height"]):
		for x in range(rules["width"]):
			var cell := Vector2i(x, y)
			var point := center(cell)
			var tile: Array = terrain.get(cell, ["floor", -1, ""])
			var color := Color("#fff4d9")
			if tile[0] == "wall":
				color = Color("#deceb0")
			elif checkpoint.has(cell):
				color = Color("#ebbe72")
			elif cell == goal:
				color = Color("#9cbaab")
			draw_rect(Rect2(point - Vector2(28, 28), Vector2(56, 56)), color)
			if tile[0] == "wall":
				for stripe in range(-18, 21, 10):
					draw_line(point + Vector2(stripe - 3, -18), point + Vector2(stripe + 5, 18), Color("#c7ad89"), 1)
			var object: Array = cargo.get(cell, ["", "", 0, ""])
			var glyph: String = str(tile[2])
			match object[1]:
				"energy_pack": glyph = "+" if not pickups.has(object[0]) else glyph
				"key": glyph = "K" if not keys.has(object[3]) else glyph
				"door": glyph = "D" if not opened.has(object[0]) else "o"
			if cell == goal:
				glyph = "G"
			if not glyph.is_empty():
				draw_string(font, point + Vector2(-7, 8), glyph, HORIZONTAL_ALIGNMENT_LEFT, -1, 19, INK)

	var cursor := position_in_grid
	for order in orders:
		var next := cursor + Vector2i(VECTORS[order])
		draw_line(center(cursor), center(next), SIGNAL, 3, true)
		draw_circle(center(next), 4, SIGNAL)
		cursor = next
	draw_circle(center(position_in_grid), 16, INK)
	draw_circle(center(position_in_grid), 8, Color("#fff3d2"))
	draw_string(font, Vector2(640, 211), "BATTERY  %02d" % battery, HORIZONTAL_ALIGNMENT_LEFT, -1, 20, INK)
	draw_string(font, Vector2(640, 255), "ORDERS   %02d" % orders.size(), HORIZONTAL_ALIGNMENT_LEFT, -1, 20, INK)
	draw_string(font, Vector2(640, 299), "TURNS    %02d" % turns, HORIZONTAL_ALIGNMENT_LEFT, -1, 20, INK)
	var message := "Plan a route through the marked signal station."
	if delivered:
		message = "Dispatch delivered."
	elif blocked != null:
		message = "Route stopped: " + str(blocked).get_slice("(", 0)
	draw_string(font, Vector2(60, 635), message, HORIZONTAL_ALIGNMENT_LEFT, -1, 17, SIGNAL)
	draw_string(font, Vector2(60, 679), "ARROWS  Add order       SPACE  Dispatch       BACKSPACE  Undo       R  Reset", HORIZONTAL_ALIGNMENT_LEFT, -1, 15, INK)

