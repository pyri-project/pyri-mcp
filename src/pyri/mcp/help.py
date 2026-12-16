"""The pyri://help resource and the pyri prompt: what an MCP client needs to know to work with PyRI."""

HELP = """\
# Working with PyRI through pyri-mcp

PyRI is a robot programming environment for industrial robots. A PyRI system is a set of Robot Raconteur services:
the variable storage (procedures, globals, the main program), the sandbox (runs procedures), the program master (runs
the main program), the device manager and the devices (robots, grippers, cameras, ...). pyri-mcp is a client of
those services: what it changes, the PyRI WebUI and the other users see at once, and the reverse.

## Procedures

- A PyRI procedure is Python source that defines a function named after the procedure. It runs in the sandbox:
  restricted Python, no imports, and the sandbox functions (list_sandbox_functions) for motion, I/O, vision and
  globals. A procedure can call other procedures by name, and proc_result_set("NAME") sets its result.
- A Blockly procedure is a visual program. read_procedure checks it out as a YAML tree
  (<name>.blockly.yaml): a block is {type: {FIELD: value, INPUT: block, STATEMENTS: [blocks]}}, a variable
  field is the variable's name. blockly_block_catalog lists the blocks; blockly_python shows the Python it compiles
  to. The write is checked by Blockly: problems name the block's place in the tree. A new one: read_procedure(name,
  kind="blockly").
- A user module is a file of normal Python (list_user_modules). Its @sandbox_function functions are called like the
  plugins' sandbox functions; its @procedure functions are procedures named module.function.
- Edit by checkout: read_procedure (or read_user_module) writes a local file; edit it with your file tools; then
  write_procedure saves it. The write is refused if someone changed it in PyRI since the checkout: merge, or force.
  Release the checkout when done.
- run_procedure runs one and returns what it printed, its result and the traceback of a failure.
- Debugging (Python 3.12+ sandboxes): debug_procedure runs one paused at its start; debug_step (over, into, out) and
  debug_continue move on and return where it paused, with the call stack; get_frame_variables shows the variables;
  set_breakpoints takes lines, or Blockly blocks by tree path (body[1]). Breakpoints pause every run, including the
  main program's: clear_breakpoints when done. Pausing doesn't hold a motion that is running.
- Resources: pyri://procedures/<name>.py, pyri://procedures/<name>.blockly.yaml and pyri://globals/<name>.json, to read
  and to subscribe to (they notify when they change in PyRI).

## The main program

The main program is the system's state machine: a list of steps, each running a procedure with arguments. When a
step's procedure ends, its result chooses what comes next, by the step's next rules: {result, op}, where op is next,
jump (to a target step), stop or error. A result with no rule takes the DEFAULT rule; with no DEFAULT rule it goes on
to the next step. A failed procedure gives the result ERROR and puts the program in its error state.

- read_program checks it out to programs/main.yaml; write_program saves it and makes the program master reload it.
  Steps are named, and keep their identity by name.
- get_program_state: running, stepping, error, the step pointer (current_step: the step that runs next, or now).
- run_program runs from the step pointer and returns at once; step_program runs one step. Follow them with
  get_program_state and get_output (what the steps print). pause_program stops after the current step;
  stop_program aborts it. clear_program_errors before running again after an error. set_step_pointer and
  clear_step_pointer move where it starts.

## Globals

- Global variables hold the data procedures share: joint poses, poses, images, numbers, strings. list_globals lists
  them (no values); get_global reads one, set_global sets one of a simple type (strings, bools, numbers, arrays).
- Tags are category:name or category:name=param, such as kind:joint_pose. list_tags lists the categories and their
  defined tags; update_tags changes a variable's tags; define_tag adds a tag to a category.
- A bundle groups variables tagged bundle:<name>=<key>, such as an image capture and the system state when it was
  taken, or the captures of an image sequence (image_sequence:<name>). list_bundles, get_bundle.
- Quiet variables (display:quiet), such as a capture's state, are hidden in lists unless show_quiet; they are
  still in their bundles.
- Configurations (such as real and sim): one is current. A per-configuration global has a value for each; the current
  configuration also chooses the active devices. set_current_configuration switches them: ask the user first.

## Devices

list_devices lists the active devices by nickname (the name procedures use, such as robot, tool or camera), with their
status (ready, error, connected, disconnected). Quiet devices (PyRI's own services) are hidden while ready.
get_device_info gives a device's identifiers, types and info.

To add a device: find_devices lists what discovery finds (find_devices(services=True) also lists raw services, which
aren't devices); add_device(nickname, device=...) adds one to the current configuration, or by node and service_name,
or by url (check_service_url first). remove_device removes one: the procedures that use it then fail, so ask the user
first. Neither works while the main program runs.

## Database snapshots in git

The whole database (procedures, user modules, globals, images, configurations, tags) can be committed to git on the
PyRI computer and pushed to a remote. git_status says whether it can be used; get_git_settings and set_git_settings
the remote, branch and author (ask the user before changing the remote; the token is set by the user, not here).
git_snapshot commits and pushes; git_history lists the snapshots. git_import restores entries from one: it is a dry
run by default, so show the user the plan and ask before importing with dry_run false.

## Plugin subtools

Plugins add subtools, named <plugin>.<name>, such as robotics.get_robot_state (a robot's joint positions, end pose,
command mode and state flags) and robotics.move_joints (a joint move, in degrees). User modules add subtools named
<module>.<name> with @tool. list_plugin_tools lists them with their argument schemas. Run read subtools with
plugin_read, and run, write and stop subtools with plugin_action. Run subtools can move hardware: ask the user first.

Subtools that run in the sandbox run like a procedure, one at a time, with a run number and output. If one is still
running after `wait` seconds, the call returns its run number: follow it with get_plugin_action, or stop it with
stop_all. Cancelling the call stops the run. Read subtools can't move hardware.

robotics.jog_to_joints and robotics.jog_joint jog the robot, as the WebUI's jog panel does, at most at the server's
--max-jog-speed (default 25%). If the robot is still moving after `wait` seconds, the call returns an action id for
get_plugin_action. robotics.stop_jog, stop_all and cancelling the call stop it. A jog is refused while a procedure
runs, and procedures and other moves are refused while it moves.

vision.view_camera shows what a camera sees, and vision.view_image a stored image, as images you can look at.
vision.capture_image saves a capture to a global (with the system state, for calibrations).

## Units

Angles are in radians and lengths in meters, in procedures, globals and sandbox functions, unless a function's doc
says otherwise (some take degrees, and say so in their name or doc).

## Safety

- run_procedure, run_program and step_program can move a real robot. Check which configuration is current
  (list_configurations) and which devices are active (list_devices) before running anything, and ask the user before
  moving real hardware.
- stop_all stops every running procedure, and with it the main program: call it first if anything goes wrong.
- run_procedure has a timeout (default 60 s): the run is stopped when it runs out. A loop that calls no sandbox
  function can't be stopped: make loops call sandbox functions, such as time_wait.
- Don't switch the configuration, delete procedures, overwrite globals or import from a snapshot without asking the
  user.

## Workflow

1. Look: list_procedures, list_globals, get_program_state, list_devices, list_sandbox_functions.
2. Edit: read_procedure (or read_program), edit the file, write_procedure (or write_program). Check the diagnostics.
3. Try: run_procedure, or step_program and run_program with get_program_state and get_output.
4. Release the checkouts when done.
"""


def prompt_text(task: str = "") -> str:
    text = HELP + "\nStart by looking at the system (step 1 of the workflow)."
    if task:
        text += f"\n\nThe task: {task}"
    return text
