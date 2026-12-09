# Panthyr FLIR PTU-D48e
Panthyr repository for the Flir PTU-D48e Pan Tilt head.


See the [Waterhypernet website](https://waterhypernet.org/equipment/) for information on the project and hardware.

[Product page](https://www.flir.eu/products/ptu-d48e/?model=D48E-SS-SS-000-SS) by FLIR.

Version numbers according to [Semantic Versioning 2.0.0](https://semver.org/).

## Connection failures and recovery

The driver logs connection, retry, reply, and recovery events through Python's
`logging` module. For an initial diagnostic deployment, configure logging
before constructing the connection, for example:

```python
import logging

logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)
```

Keep the logs together with the application version and PTU firmware version.
DEBUG logs include every command and reply. Configure the application's
logging separately if it already manages log handlers.

The driver reconnects a failed TCP connection on the next transaction; a
reconnection does not reset or calibrate the axes. Only the known read-only
queries `PP`, `TP`, `PR`, `TR`, and `O` are retried automatically, once, on a
new connection. Other queries and all commands are never automatically
replayed.

If a command fails or returns an unexpected reply, its outcome may be unknown:
it might already have executed. The driver raises the original exception, sets
`head.uncertain_command`, and blocks subsequent commands with
`PTHeadUncertainState`. The same applies if a move cannot be verified. The
five read-only queries above remain available for diagnosis, even after a
failed initialization. Other queries are treated as potentially
state-changing. A connection failure before sending is also treated
conservatively as an unknown outcome.

During supervised testing, inspect the head and its state, then call
`head.acknowledge_uncertain_state()` only when it is safe to resume. This
method does not stop motion, check position, reconnect, or calibrate. An
acknowledgement after failed initialization does not initialize the head;
initialization must still succeed before normal operation. `head.initialize()`
with `do_reset=True` can move the axes for calibration.

**This is a supervised-test recovery policy, not autonomous offshore
recovery.** The supervisor must handle the exception and decide whether to
enter a safe state or power-cycle and recalibrate. The uncertainty flag exists
only on the current `PTHead` object: it is not persisted across object or
process restarts, and direct use of the connection bypasses it. A power cycle
or new object must not be assumed to preserve calibration or position.
Position queries alone do not prove that motion has stopped or that it is safe
to resume. The driver does not control power or determine the physical state.

Close the connection with `connection.close()` when it is no longer needed.
The driver expects a single application/controller to own the PTU; separate
clients may interfere with replies. Unexpected data after the initial banner
is logged as a connection error rather than attributed to a later command.

Run the hardware-free tests with `python -m unittest discover -s tests -v`.

## Standalone endurance and failure diagnostics

On the BeagleBone, with this version of the library installed, start the test
inside an interactive SSH/tmux session. Power the PTU separately using your
GPIO setup; this program does not control power. Ensure the entire calibration
and movement path is clear:

```bash
python -m panthyr_flir_ptu_d48e.endurance --ip 192.168.100.105
```

The program shows its configuration and requires `START` before connecting,
calibrating, or moving. It runs only from **18:00 until 08:00 Europe/Brussels
time**, including daylight-saving changes. When started during the day, it
waits until 18:00 before connecting and calibrating. At 08:00 it allows the
current operation (which may contain multiple PTU commands) to finish, then
pauses until 18:00; pending initialization or parking is deferred. It does not
halt, park automatically, disconnect, or power off during the pause. The head
must remain powered and safe throughout, including while it resumes each night.
Failure diagnostics remain available, including during the day.

The BeagleBone must have the correct system clock and Europe/Brussels time-zone
data installed. The program fails explicitly if the time zone is unavailable.
By default, it calibrates a slipring-equipped head,
then alternates heading/elevation targets `(-90, -60)` and `(90, 0)` degrees,
waiting 60 seconds **after each completed move**. To select a different
pattern or interval, for example:

```bash
python -m panthyr_flir_ptu_d48e.endurance --ip 192.168.100.105 \
  --pan-a -90 --tilt-a -60 --pan-b 90 --tilt-b 0 --interval 60
```

Use `--no-slipring` if appropriate and `--help` for the other options. Only
choose positions and a calibration path that are safe for the actual rig.
Keep the tmux session running when disconnecting SSH.

Logs are appended to `/home/panthyr/data/logs/dying_head_logs.log`; use
`--log-file` to change this. They include raw PTU commands/replies, exceptions,
and network diagnostic output, including IP and interface information. Review
them for sensitive information before sharing.

At the first PTU failure the test stops issuing movement commands, records the
failure, collects route/interface/neighbour and ping information, and presents
a menu. It also checks TCP socket state and attempts a fresh TCP connection
without sending a command. You can repeat those checks, try another connection, query only
`PP`/`TP`, or record observations from another computer. Close the other
computer's PTU connection before querying from the BeagleBone. The program
never automatically resumes, acknowledges uncertain motion, or power-cycles
the head; collect evidence before resetting it. The menu exits with a nonzero
status. If the terminal closes, diagnostics end and the log remains available.

Pressing Ctrl+C exits the program but **does not halt the head**: a motion or
calibration already in progress may continue. Follow your rig's independent
safety procedure. Position query results alone do not prove motion has stopped
or calibration is valid.

### Measurement-like profile

The continuous endurance test does not reproduce all worker behavior. The
optional measurement profile queries head voltage and temperatures (`O`)
before each move, and parks at `(0, -85)` after 40 moves, as the worker does
after a measurement. It then starts another cycle with the head still powered.
For example:

```bash
python -m panthyr_flir_ptu_d48e.endurance --ip 192.168.100.105 \
  --profile measurement --positions-per-cycle 40 --interval 20
```

The two alternating targets remain configurable with the pan/tilt options
above. `--reinit-every N` re-sends the init/config commands (limits, speeds,
acceleration, power modes; no axis reset) every N moves (default 40, 0 disables), and `--nagle on|off`
selects whether Nagle is left enabled (`on`) or disabled via TCP_NODELAY
(`off`). The default is `off`, matching the worker. FLIR's PuTTY guidance is to clear
"Disable Nagle's algorithm", so try `--nagle on` in a second run.
Change one at a time between runs. The interval is a delay after each move (and after parking when a
cycle ends), not a precise cycle duration. Check that the park position and
the entire route to it are safe before starting.

This is **not** a full worker simulation: it calibrates only once, does not
power-cycle the head or other devices, exercise serial sensors/camera, use the
real measurement protocol, or recreate the worker's timing and network load.
`O` values are point-in-time head readings and cannot rule out brief voltage
dips. Compare a run with the normal sensors powered and one without, changing
one factor at a time; operate their power separately. Keep the same head,
cabling and driver version where possible.
