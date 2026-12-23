"""
G-code controller for motion systems.

This module provides a Python interface for controlling G-code compatible motion
systems (e.g., QuBot) via serial communication. All movements are executed in
absolute coordinates, with relative moves converted to absolute internally.
Supports homing and position synchronization.
"""

import re
import logging
import asyncio
import math
from dataclasses import dataclass
from typing import Optional, Dict, Tuple, Union

from ..serialcontroller import SerialController
from ..geometry import Position


@dataclass(frozen=True)
class GrblStatusReport:
    """One parsed GRBL realtime status report."""

    state: str
    position: Position
    raw: str


@dataclass
class AxisLimits:
    """Holds min/max limits for an axis."""

    min: float
    max: float

    def validate(self, value: float) -> None:
        """
        Validate that a value is within the axis limits.

        Args:
            value: Value to validate

        Raises:
            ValueError: If value is outside the limits
        """
        if not math.isfinite(value):
            raise ValueError(f"Value {value} must be finite")
        if not (self.min <= value <= self.max):
            raise ValueError(
                f"Value {value} outside axis limits [{self.min}, {self.max}]"
            )


class GrblHALController(SerialController):
    """
    Controller for G-code compatible motion systems.

    This class provides methods for controlling multi-axis motion systems that
    understand G-code commands. All movements are executed in absolute coordinates,
    with relative moves converted to absolute internally. Supports homing and
    position synchronization.

    Attributes:
        DEFAULT_FEEDRATE: Default feed rate in mm/min (3000)
        MAX_FEEDRATE: Maximum allowed feed rate in mm/min (3000)
        TOLERANCE: Position synchronization tolerance in mm (0.01)
    """

    DEFAULT_FEEDRATE = 3000  # mm/min
    MAX_FEEDRATE = 3000  # mm/min
    MAX_Z_FEED_RATE = 1000 # mm/min
    TOLERANCE = 0.01  # tolerance for position sync in mm
    SAFE_MOVE_HEIGHT = -5 # safe height for Z axis in mm

    PROTOCOL_TERMINATOR = "\r"
    VALID_AXES = "XYZ"

    def __init__(
        self,
        port_name: Optional[str] = None,
        baudrate: int = 115200,
        timeout: int = SerialController.DEFAULT_TIMEOUT,
        feed: int = DEFAULT_FEEDRATE,
        z_feed: int = MAX_Z_FEED_RATE,
        z_motion: str = "safe_height",
    ):
        """
        Initialize the G-code controller.

        Args:
            port_name: Serial port name (e.g., '/dev/ttyACM0' or 'COM3')
            baudrate: Baud rate for serial communication. Defaults to 9600.
            timeout: Timeout in seconds for operations. Defaults to 20.
            feed: Initial feed rate in mm/min. Defaults to 3000.
        """
        super().__init__(
            port_name,
            baudrate,
            timeout,
            dtr=False,
            rts=False,
            boot_wait=3.0,
        )

        self._logger = logging.getLogger(__name__)
        self._logger.info(
            "RepRapController initialized with port='%s', baudrate=%s, timeout=%s",
            port_name,
            baudrate,
            timeout,
        )

        # Tracks internal position state
        self._current_position = Position(x=0.0, y=0.0, z=0.0)
        self._feed: int = feed
        self._z_feed: int = z_feed
        self._max_feedrate: int = self.MAX_FEEDRATE
        if z_motion not in {"safe_height", "directional"}:
            raise ValueError(
                f"z_motion must be 'safe_height' or 'directional', got {z_motion!r}"
            )
        self._z_motion = z_motion

        # Initialize axis limits with default values
        self._axis_limits: Dict[str, AxisLimits] = {
            "X": AxisLimits(0, 0),
            "Y": AxisLimits(0, 0),
            "Z": AxisLimits(0, 0),
        }

    @property
    def feed(self) -> int:
        """Get the current feed rate in mm/min."""
        return self._feed

    @feed.setter
    def feed(self, new_feed: int) -> None:
        """
        Set the movement feed rate, enforcing the maximum limit.

        Args:
            new_feed: New feed rate in mm/min (must be > 0)

        Raises:
            ValueError: If feed rate is not positive
        """
        if new_feed <= 0:
            error_msg = (
                f"Attempted to set invalid feed rate: {new_feed}. Must be > 0."
            )
            self._logger.error(error_msg)
            raise ValueError(error_msg)

        if new_feed > self._max_feedrate:
            self._logger.warning(
                "Requested feed rate (%s) exceeds maximum (%s). "
                "Setting feed rate to maximum: %s.",
                new_feed,
                self._max_feedrate,
                self._max_feedrate,
            )
            self._feed = self._max_feedrate
        else:
            self._feed = new_feed
            self._logger.debug("Feed rate set to: %s mm/min.", self._feed)

    def _build_command(self, command: str, value: Optional[str] = None) -> str:
        """
        Build a G-code command with terminator.

        Args:
            command: G-code command string (without terminator)

        Returns:
            Complete command string with terminator
        """
        return f"{command}{self.PROTOCOL_TERMINATOR}"

    def execute_checked(self, command: str, timeout: Optional[int] = None) -> str:
        """Send one line and return its reply, which must end in ``ok``.

        ``execute`` returns whatever came back, including ``error:9``. Use this for
        lines an edge writes itself, such as ``$X``, ``M8``, or a servo command.

        Raises:
            RuntimeError: If the reply has an ``error`` or ``ALARM`` line, or no final ``ok``.
        """
        response = (
            self.execute(command=command)
            if timeout is None
            else self.execute(command=command, timeout=timeout)
        )
        if not isinstance(response, str):
            raise RuntimeError(f"Command {command} failed: no valid response")

        lines = [line.strip() for line in response.splitlines() if line.strip()]
        lowered = [line.lower() for line in lines]
        if (
            not lines
            or any(line.startswith(("error", "alarm")) for line in lowered)
            or lowered[-1] != "ok"
        ):
            raise RuntimeError(f"Command {command} failed: {response}")
        return response

    def _wait_for_move(self, timeout: Optional[int] = None) -> None:
        """
        Wait for the current move to complete (G4 P0 command).
        
        This sends the G4 P0 command which waits for all moves in the queue to complete
        before continuing. This ensures that position updates are accurate.
        """
        self.execute_checked("G4 P0", timeout=timeout)

    def _validate_axis(self, axis: str) -> str:
        """
        Validate and normalize an axis name.

        Args:
            axis: Axis name to validate

        Returns:
            Uppercase axis name

        Raises:
            ValueError: If axis is not valid
        """
        axis_upper = axis.upper()
        if axis_upper not in self.VALID_AXES:
            self._logger.error(
                "Invalid axis '%s' provided. Must be one of: %s.",
                axis_upper,
                ", ".join(self.VALID_AXES),
            )
            raise ValueError(
                f"Invalid axis. Must be one of: {', '.join(self.VALID_AXES)}."
            )
        return axis_upper

    def _validate_move_positions(
        self,
        position: Position,
    ) -> None:
        """
        Validate that move positions are within axis limits.

        Only validates axes that are present in the position. Raises ValueError
        if any position is outside the configured limits.

        Args:
            position: Position object to validate

        Raises:
            ValueError: If any position is outside the axis limits
        """
        if position.has_axis("x"):
            if "X" in self._axis_limits:
                try:
                    self._axis_limits["X"].validate(position.x)
                except ValueError as e:
                    self._logger.error("Move validation failed for X axis: %s", e)
                    raise
        if position.has_axis("y"):
            if "Y" in self._axis_limits:
                try:
                    self._axis_limits["Y"].validate(position.y)
                except ValueError as e:
                    self._logger.error("Move validation failed for Y axis: %s", e)
                    raise
        if position.has_axis("z"):
            if "Z" in self._axis_limits:
                try:
                    self._axis_limits["Z"].validate(position.z)
                except ValueError as e:
                    self._logger.error("Move validation failed for Z axis: %s", e)
                    raise

    def set_axis_limits(
        self, axis: str, min_val: float, max_val: float
    ) -> None:
        """
        Set the min/max limits for an axis.

        Args:
            axis: Axis name ('X', 'Y', 'Z')
            min_val: Minimum allowed value
            max_val: Maximum allowed value

        Raises:
            ValueError: If axis is unknown or min >= max
        """
        axis = self._validate_axis(axis)

        if not (math.isfinite(min_val) and math.isfinite(max_val)):
            raise ValueError("axis limits must be finite")
        if min_val >= max_val:
            raise ValueError("min must be < max")

        self._axis_limits[axis] = AxisLimits(min_val, max_val)
        self._logger.info(
            "Set limits for axis %s: [%s, %s]", axis, min_val, max_val
        )

    def get_axis_limits(
        self, axis: Optional[str] = None
    ) -> Union[AxisLimits, Dict[str, AxisLimits]]:
        """
        Get the current limits for an axis or all axes.

        Args:
            axis: Optional axis name ('X', 'Y', 'Z'). If None, returns all limits.

        Returns:
            If axis is specified: AxisLimits object with min and max values.
            If axis is None: Dictionary of all axis limits.

        Raises:
            ValueError: If axis is unknown (only when axis is provided)
        """
        if axis is None:
            return self._axis_limits.copy()
        axis = self._validate_axis(axis)
        return self._axis_limits[axis]

    def read_status(self) -> GrblStatusReport:
        """
        Query one realtime status report and require state plus XYZ MPos.

        Raises:
            RuntimeError: If the controller returns no complete status report.
        """
        raw = self.execute("?")
        if not isinstance(raw, str) or not raw.strip():
            raise RuntimeError(f"GRBL status query failed: {raw!r}")

        state_match = re.search(r"<([^|>]+)", raw)
        mpos_match = re.search(
            r"MPos:(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)",
            raw,
        )
        if state_match is None or mpos_match is None:
            raise RuntimeError(f"GRBL status report is incomplete: {raw!r}")

        return GrblStatusReport(
            state=state_match.group(1),
            position=Position(
                x=float(mpos_match.group(1)),
                y=float(mpos_match.group(2)),
                z=float(mpos_match.group(3)),
            ),
            raw=raw,
        )

    def halt(self) -> None:
        """Send GRBL realtime feed-hold ``!`` without waiting for the command lock.

        ``!`` is one byte and does not use the ``ok`` exchange. Emergency stop
        calls this while another command may still be inside ``execute``.
        """
        port = self._serial
        if port is None or not getattr(port, "is_open", False):
            raise RuntimeError(
                "GRBL serial port is not open. The controller may still be moving."
            )
        port.write(b"!")
        port.flush()

    def send_immediate(self, command: str) -> None:
        """Write one line without the command lock and without waiting for ``ok``.

        Emergency stop uses this for a valve line while a move may still hold
        ``execute``. GRBL queues that line. It does not run during a feed hold
        until the hold is cleared.
        """
        port = self._serial
        if port is None or not getattr(port, "is_open", False):
            raise RuntimeError(
                "GRBL serial port is not open. The controller may still be moving."
            )
        port.write(self._build_command(command).encode("ascii"))
        port.flush()

    def read_hardware_feed_limits(self) -> int:
        """Set the XY ceiling from GRBL ``$110`` and ``$111``, in mm/min.

        The ceiling is the lower of the two positive rates. If neither is
        published, the ceiling stays 3000 mm/min. A positive ``$112`` caps the
        Z feed. The current XY feed is lowered only when it is above the ceiling.

        Returns:
            int: The XY ceiling now in force.
        """
        try:
            response = self.execute("$$")
        except Exception:
            self._logger.warning(
                "Could not read GRBL max rates. XY feed ceiling stays %s mm/min.",
                self._max_feedrate,
            )
            return self._max_feedrate
        rates: Dict[str, float] = {}
        for line in str(response).splitlines():
            text = line.strip()
            for axis, key in (("X", "$110"), ("Y", "$111"), ("Z", "$112")):
                if not text.startswith(f"{key}="):
                    continue
                try:
                    rates[axis] = float(text.split("=", 1)[1].split()[0])
                except ValueError:
                    continue
        xy = [rates[axis] for axis in ("X", "Y") if rates.get(axis, 0) > 0]
        self._max_feedrate = int(min(xy)) if xy else self.MAX_FEEDRATE
        if self._feed > self._max_feedrate:
            self._feed = self._max_feedrate
        z_rate = rates.get("Z", 0)
        if z_rate > 0 and self._z_feed > z_rate:
            self._z_feed = int(z_rate)
        self._logger.info(
            "XY feed ceiling is %s mm/min. Feed is %s mm/min.",
            self._max_feedrate,
            self._feed,
        )
        return self._max_feedrate

    def home(self, axis: Optional[str] = None, *, verify_origin: bool = False) -> None:
        """
        Home one or all axes ($H command).

        Args:
            axis: Optional axis to home ('X', 'Y', 'Z').
                  If None, homes all axes.

        Raises:
            ValueError: If an invalid axis is provided
        """
        if axis:
            axis = self._validate_axis(axis)
            cmd = f"$H{axis}"
            home_target = axis
        else:
            cmd = "$H"
            home_target = "All"

        self._logger.info("[%s] homing axis/axes: %s **", cmd, home_target)
        self.execute_checked(command=cmd, timeout=90) # 90 seconds timeout for homing
        if verify_origin:
            report = self.read_status()
            self._require_verified_home(report, axis)
        self._logger.info("Homing of %s completed.\n", home_target)

        # Update internal position (optimistic zeroing)
        if axis:
            self._current_position[axis.lower()] = 0.0
        else:
            self._current_position = Position(x=0.0, y=0.0, z=0.0)

        self._logger.debug(
            "Internal position updated (optimistically zeroed) to %s",
            self._current_position,
        )

    def _require_verified_home(
        self,
        report: GrblStatusReport,
        axis: Optional[str],
    ) -> None:
        """Require Idle and a zero machine position for the homed axes."""
        axes = (axis.lower(),) if axis else ("x", "y", "z")
        mismatches = {
            name: getattr(report.position, name)
            for name in axes
            if abs(getattr(report.position, name)) > self.TOLERANCE
        }
        if report.state != "Idle" or mismatches:
            raise RuntimeError(
                "Homing did not finish Idle at controller zero: "
                f"state={report.state}, mpos={report.position}"
            )

    def move_absolute(
        self,
        position: Position,
        feed: Optional[int] = None,
        *,
        apply_safe_z: bool = True,
        timeout: Optional[int] = None,
    ) -> Position:
        """
        Move to an absolute position (G90 + G1 command).

        Args:
            position: Target Position object. Missing axes will use current position values.
            feed: Feed rate for this move (optional, uses current feed if not specified)

        Raises:
            ValueError: If any position is outside the axis limits

        Examples:
            >>> pos = Position(x=10, y=20, z=30)
            >>> controller.move_absolute(position=pos)
            >>> # Partial position (only x and y specified)
            >>> pos = Position(x=10, y=20)
            >>> controller.move_absolute(position=pos)  # z uses current value
        """
        # Validate positions before executing move
        self._validate_move_positions(position=position)

        feed_rate = feed if feed is not None else self._feed
        self._logger.info(
            "Preparing absolute move to X:%s, Y:%s, Z:%s at F:%s",
            position.x,
            position.y,
            position.z,
            feed_rate,
        )

        return self._execute_move(
            position=position,
            feed=feed_rate,
            apply_safe_z=apply_safe_z,
            timeout=timeout,
        )

    def move_relative(
        self,
        position: Position,
        feed: Optional[int] = None,
        *,
        apply_safe_z: bool = True,
    ) -> Position:
        """
        Move relative to the current position (converted to absolute move internally).

        Args:
            position: Relative Position object. Only axes specified in position will move.
            feed: Feed rate for this move (optional, uses current feed if not specified)

        Raises:
            ValueError: If any resulting absolute position is outside the axis limits

        Examples:
            >>> # Move relative in x and y only
            >>> pos = Position(x=10, y=20)
            >>> controller.move_relative(position=pos)
            >>> # Move relative in all axes
            >>> pos = Position(x=10, y=20, z=5)
            >>> controller.move_relative(position=pos)
        """
        # Convert relative movements to absolute positions
        # Only move axes that are specified in the position
        abs_x = self._current_position.x
        abs_y = self._current_position.y
        abs_z = self._current_position.z

        if position.has_axis("x"):
            abs_x = self._current_position.x + position.x
        if position.has_axis("y"):
            abs_y = self._current_position.y + position.y
        if position.has_axis("z"):
            abs_z = self._current_position.z + position.z

        # Create absolute position for validation and execution
        abs_position = Position(x=abs_x, y=abs_y, z=abs_z)
        
        # Validate absolute positions before executing move
        self._validate_move_positions(position=abs_position)

        feed_rate = feed if feed is not None else self._feed
        self._logger.info(
            "Preparing relative move by dX:%s, dY:%s, dZ:%s at F:%s",
            position.x if position.has_axis("x") else 0,
            position.y if position.has_axis("y") else 0,
            position.z if position.has_axis("z") else 0,
            feed_rate,
        )

        return self._execute_move(
            position=abs_position,
            feed=feed_rate,
            apply_safe_z=apply_safe_z,
        )

    def _execute_directional_move(
        self,
        position: Position,
        feed: int,
        *,
        needs_x_move: bool,
        needs_y_move: bool,
        needs_z_move: bool,
        timeout: Optional[int] = None,
    ) -> Position:
        """Send an absolute G1. Z goes first only when the target is higher.

        A move that rises sends Z, then XY. A move that descends sends XY,
        then Z. The move does not detour to ``SAFE_MOVE_HEIGHT``.
        """
        self.execute_checked("G90", timeout=timeout)
        ascending = position.z > self._current_position.z + self.TOLERANCE
        if needs_z_move and (ascending or not (needs_x_move or needs_y_move)):
            self.execute_checked(f"G1 Z{position.z} F{self._z_feed}", timeout=timeout)
            self._wait_for_move(timeout=timeout)
            self._current_position.z = position.z
            needs_z_move = False
        if needs_x_move or needs_y_move:
            move_cmd = "G1"
            if needs_x_move:
                move_cmd += f" X{position.x}"
            if needs_y_move:
                move_cmd += f" Y{position.y}"
            move_cmd += f" F{feed}"
            self.execute_checked(move_cmd, timeout=timeout)
            self._wait_for_move(timeout=timeout)
            if needs_x_move:
                self._current_position.x = position.x
            if needs_y_move:
                self._current_position.y = position.y
        if needs_z_move:
            self.execute_checked(f"G1 Z{position.z} F{self._z_feed}", timeout=timeout)
            self._wait_for_move(timeout=timeout)
            self._current_position.z = position.z
        return self._current_position

    def _execute_move(
        self,
        position: Position,
        feed: int,
        *,
        apply_safe_z: bool = True,
        timeout: Optional[int] = None,
    ) -> Position:
        """
        Internal helper for executing G1 move commands with safe movement pattern.
        All coordinates are treated as absolute positions.

        Safe move pattern:
        1. If X or Y movement is needed, first move Z to safe height
        2. Then move X, Y to target
        3. Finally move Z to target

        Args:
            position: Position with absolute positions for X, Y, Z axes
            feed: Feed rate for the move
        """
        # Check if any movement is needed
        needs_x_move = abs(position.x - self._current_position.x) > self.TOLERANCE
        needs_y_move = abs(position.y - self._current_position.y) > self.TOLERANCE
        needs_z_move = abs(position.z - self._current_position.z) > self.TOLERANCE
        
        if not (needs_x_move or needs_y_move or needs_z_move):
            self._logger.warning(
                "Move command issued without any axis movement. Skipping transmission."
            )
            return

        if self._z_motion == "directional":
            return self._execute_directional_move(
                position,
                feed,
                needs_x_move=needs_x_move,
                needs_y_move=needs_y_move,
                needs_z_move=needs_z_move,
                timeout=timeout,
            )

        # Validate generated waypoints before transmitting any command. The safe
        # Z lift is part of the move path and must remain inside configured limits.
        if apply_safe_z and (needs_x_move or needs_y_move):
            self._validate_move_positions(Position(z=self.SAFE_MOVE_HEIGHT))

        # Step 0: Ensure absolute mode is active
        self.execute_checked("G90", timeout=timeout)

        if not apply_safe_z:
            move_cmd = "G1"
            if needs_x_move:
                move_cmd += f" X{position.x}"
            if needs_y_move:
                move_cmd += f" Y{position.y}"
            if needs_z_move:
                move_cmd += f" Z{position.z}"
            move_cmd += f" F{feed}"
            self.execute_checked(move_cmd, timeout=timeout)
            self._wait_for_move(timeout=timeout)
            if needs_x_move:
                self._current_position.x = position.x
            if needs_y_move:
                self._current_position.y = position.y
            if needs_z_move:
                self._current_position.z = position.z
            return self._current_position

        # Step 1: Move Z to SAFE_MOVE_HEIGHT if XY movement is needed
        if needs_x_move or needs_y_move:
            self._logger.debug(
                "Safe move: Raising Z to safe height (%s) before XY movement", self.SAFE_MOVE_HEIGHT
            )
            move_cmd = f"G1 Z{self.SAFE_MOVE_HEIGHT} F{self._z_feed}"
            self.execute_checked(move_cmd)
            self._wait_for_move()
            self._current_position.z = self.SAFE_MOVE_HEIGHT
            self._logger.debug("Z moved to safe height (%s)", self.SAFE_MOVE_HEIGHT)

            needs_z_move = abs(position.z - self._current_position.z) > self.TOLERANCE

        # Step 2: Move X, Y to target
        if needs_x_move or needs_y_move:
            move_cmd = "G1"
            if needs_x_move:
                move_cmd += f" X{position.x}"
            if needs_y_move:
                move_cmd += f" Y{position.y}"
            move_cmd += f" F{feed}"

            self._logger.debug("Executing XY move command: %s", move_cmd)
            self.execute_checked(move_cmd)
            self._wait_for_move()

            # Update position for moved axes
            if needs_x_move:
                self._current_position.x = position.x
            if needs_y_move:
                self._current_position.y = position.y

        # Step 3: Move Z to target
        if needs_z_move:
            move_cmd = f"G1 Z{position.z} F{self._z_feed}"
            self.execute_checked(move_cmd)
            self._wait_for_move()
            self._current_position.z = position.z
        self._logger.debug("New internal position: %s", self._current_position)
        
        return self._current_position

    async def get_position(self) -> Position:
        """
        Get the current machine position (? status report) asynchronously.

        This method can be called even when the machine is moving from other commands,
        as it runs the blocking serial communication in a separate thread.
        
        If the ? command takes more than 1 second to respond, falls back to
        returning the internally tracked position instead.

        Returns:
            Position containing X, Y, and Z positions

        Note:
            Returns an empty Position if the query fails or no positions are found.
        """
        self._logger.info("Querying current machine position (?).")
        try:
            res: str = await asyncio.wait_for(
                asyncio.to_thread(self.execute, "?"),
                timeout=1.0
            )
            
            # Parse grblHAL status report: <Status|MPos:X,Y,Z|...>
            mpos_match = re.search(r"MPos:(-?[\d.]+),(-?[\d.]+),(-?[\d.]+)", res)
            if not mpos_match:
                self._logger.error("Failed to parse MPos from status report: %s", res)
                return Position()

            position = Position(
                x=float(mpos_match.group(1)),
                y=float(mpos_match.group(2)),
                z=float(mpos_match.group(3)),
            )
            self._logger.info("Query position complete. Retrieved positions: %s", position)
            return position
        except asyncio.TimeoutError:
            self._logger.info(
                "? command timed out after 1 second. Falling back to internal position."
            )
            return self.get_internal_position()

    def _sync_position(self) -> Tuple[bool, Position]:
        """
        Synchronize internal position with actual machine position.

        Queries the machine position and compares it with the internal position.
        If a discrepancy greater than the tolerance is found, attempts to correct
        it by moving to the internal position.

        Returns:
            Tuple of (adjustment_occurred: bool, final_position: Position)
            where adjustment_occurred is True if a correction move was made.

        Note:
            This method may recursively call itself if a correction move is made.
            Since this method calls move_absolute (which is blocking), it remains
            synchronous. The async get_position() is called using asyncio.run().
        """
        self._logger.info("Starting position synchronization check (?).")

        # Query the actual machine position (async method called from sync context)
        queried_position = asyncio.run(self.get_position())

        if not queried_position.get_axes():
            self._logger.error("Query position failed. Cannot synchronize.")
            raise ValueError("Query position failed. Cannot synchronize.")

        # Compare internal vs. queried position
        axis_keys = ["x", "y", "z"]
        adjustment_needed = False

        for axis in axis_keys:
            axis_upper = axis.upper()
            if (
                self._current_position.has_axis(axis)
                and queried_position.has_axis(axis)
                and abs(self._current_position[axis] - queried_position[axis])
                > self.TOLERANCE
            ):
                self._logger.warning(
                    "Position mismatch found on %s axis: Internal=%.3f, Queried=%.3f",
                    axis_upper,
                    self._current_position[axis],
                    queried_position[axis],
                )
                adjustment_needed = True
            elif queried_position.has_axis(axis):
                # Update internal position with queried position if it differs slightly
                self._current_position[axis] = queried_position[axis]

        # Perform re-synchronization move if needed
        if adjustment_needed:
            self._logger.info(
                "** DISCREPANCY DETECTED. Moving robot to internal position: %s **",
                self._current_position,
            )

            try:
                self.move_absolute(position=self._current_position.copy())
                self._logger.info("Synchronization move successfully completed.")

                # Recursive call to verify position after move
                return self._sync_position()
            except (ValueError, RuntimeError, OSError) as e:
                self._logger.error("Synchronization move failed: %s", e)
                adjustment_needed = False

        if adjustment_needed:
            self._logger.info(
                "Position check complete. Internal position is synchronized with machine."
            )
        else:
            self._logger.info("No adjustment was made.")

        return adjustment_needed, self._current_position.copy()

    def get_info(self) -> str:
        """
        Query GRBL build information ($I command).

        Returns:
            Machine build information string from the device
        """
        self._logger.info("Querying GRBL build information ($I).")
        return self.execute("$I")

    def get_internal_position(self) -> Position:
        """
        Get the internally tracked position.

        Returns:
            Position containing the current internal position for all axes
        """
        self._logger.debug("Returning internal position: %s", self._current_position)
        return self._current_position.copy()