# Derives the CAO window's layout from a base `main` layout.
#   jq --argjson props "$(cat layouts/props.default.json)" [--argjson toast true] -f make-window.jq main.json > cao-window.json
# The base may be Herdr's own `main` (the shape of Herdr 0.1.16 to 0.1.19, or the one Herdr 0.1.20 brought) or a layout
# this script derived earlier (also the earlier three-block one). The script
#   1. removes every block of the mod `cao-window-side`, wherever it stands, and adds the two left blocks:
#      `cao-sessions` above `cao-agents`, each of weight 1;
#   2. sets the fields of the top bar (`cao-window-tabs`), the right sidebar (`cao-window-panel`) and the `status` block
#      on the blocks where they stand. When the base has none it adds the top bar first in `work` and the right sidebar
#      last in `sheet` (Herdr 0.1.20's rounded pane area, which holds Herdr's own panel) or, without a `sheet`, last in
#      `work-body`. Herdr up to 0.1.19 has a `status` block, whose size and place stay; Herdr 0.1.20 has none, so a
#      28 px `status` block is put at the bottom of `work`, in place of the empty row `work-bottom` when there is one;
#   3. removes only Herdr's own `spaces`, `agents` and `tabs` blocks, sets the root `toast` key only with
#      `--argjson toast true`, and stamps `props` on every CAO block;
#   4. lets the user drag the left sidebar's edge: the `sidebar` column keeps its width (the base's 268 px)
#      and gets the range `min` 44 and `max` 640. The minimum is the rail: Herdr's own fold asks for a 76 px
#      rail on macOS and 44 px elsewhere, and a larger minimum would clamp it. Under 200 px the window's mods draw
#      their rail form (Herdr's own draw theirs under 160 px; this window's lists need the 200 px they had). What
#      lets the edge drag is the ROOT row's `resizable` (default true: the boundaries between its children drag), so
#      the root is set to true; the sidebar column's own `resizable: false` stays, because it locks only the
#      boundaries between its own children (brand, lists, footer), which are fixed blocks.
#   5. points the sidebar's top row, which Herdr draws as its logo and the text "Herdr", at the window's own
#      `cao-window-brand` mod, which draws the same row with "CAO". That row is the `brand` block of Herdr's
#      `workspace-chrome` mod up to 0.1.19, and the `sidebar-top` block of Herdr's `sheet-side` mod (props.part "top")
#      from 0.1.20. Only that block, and only when its mod is Herdr's or already ours: the sidebar footer (the same Herdr
#      mod) stays Herdr's, a top row of any other mod or part or with no content is left as it is, and a base with no
#      such block is not given one.
# A second run on its own output changes nothing. A base layout without an anchor the script needs, or props
# that are not a JSON object, is refused: jq exits 5, names the problem and prints nothing.
def has_id($i): any(.. | objects; (.id? // "") == $i);
def need($i):
  if has_id($i) then .
  else error("make-window.jq: the base layout has no \"" + $i + "\" block or column; Herdr's main changed shape (see README, Troubleshooting)")
  end;
def cao_mod: ((.content? // null) | if type == "object" then ((.mod? // "") | tostring) else "" end);
def is_cao: cao_mod | startswith("cao-window-");
def is_side: cao_mod == "cao-window-side";
def is_herdr_own: ((.id? // "") | IN("spaces", "agents", "tabs"));
def part: ((.content? // null) | if type == "object" then ((.props? // null) | if type == "object" then (.part? // null) else null end) else null end);
def brand_row:
  ((.id? // "") == "brand" and (cao_mod | IN("workspace-chrome", "cao-window-brand")))
  or ((.id? // "") == "sidebar-top" and ((cao_mod == "sheet-side" and part == "top") or cao_mod == "cao-window-brand"));
def without_children(pred):
  if type == "object" and ((.children? // null) | type) == "array"
  then .children |= map(select(pred | not))
  else . end;
def side($id; $section):
  {id: $id, type: "block", size: {weight: 1}, min: 34,
   content: {mod: "cao-window-side", props: ($props + {section: $section})}};
def top_bar:
  {id: "cao-window-tabs", type: "block", size: {px: 34}, min: 34, window_drag: true,
   content: {mod: "cao-window-tabs", props: $props}};
def right_sidebar:
  {id: "cao-window-panel", type: "block", size: {px: 368}, hidden: true, min: 280, max: 900,
   content: {mod: "cao-window-panel", props: $props}};
def status_bar:
  {id: "status", type: "block", size: {px: 28}, content: {mod: "cao-window-status", props: $props}};
def with_status_bar:
  if any(.children[]?; (.id? // "") == "work-bottom")
  then .children |= map(if (.id? // "") == "work-bottom" then status_bar else . end)
  else .children = (.children // []) + [status_bar] end;
def at_id($i; f): if type == "object" and (.id? // "") == $i then f else . end;
def drag_range: .min = 44 | .max = 640;

(if ($props | type) == "object" then .
 else error("make-window.jq: --argjson props must be a JSON object")
 end)
| need("sidebar-lists") | need("work") | need("work-body")
| walk(without_children(is_side))
| walk(at_id("sidebar-lists"; .children = [side("cao-sessions"; "sessions"), side("cao-agents"; "agents")] + (.children // [])))
| if has_id("cao-window-tabs") then . else walk(at_id("work"; .children = [top_bar] + (.children // []))) end
| if has_id("cao-window-panel") then .
  else (if has_id("sheet") then "sheet" else "work-body" end) as $at | walk(at_id($at; .children = (.children // []) + [right_sidebar])) end
| if has_id("status") then . else walk(at_id("work"; with_status_bar)) end
| walk(at_id("cao-window-tabs"; . + top_bar)
       | at_id("cao-window-panel"; . + right_sidebar)
       | at_id("status"; .content = {mod: "cao-window-status", props: $props}))
| walk(without_children(is_herdr_own))
| walk(at_id("root"; .resizable = true) | at_id("sidebar"; drag_range))
| walk(if type == "object" and brand_row then .content = {mod: "cao-window-brand"} else . end)
| walk(if type == "object" and is_cao
       then .content.props = ($props + (if ((.content.props? // null) | type) == "object" and (.content.props.section? // null) != null then {section: .content.props.section} else {} end))
       else . end)
| if ($ARGS.named.toast // false) == true then .toast = "cao-window-toast"
  elif (.toast? // null) == "cao-window-toast" then del(.toast)
  else . end
