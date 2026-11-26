"""Serial drivers and simulated substitutes for VICI valves and Aladdin syringe pumps.

Real driver constructors open and configure serial ports. Simulated drivers
store state without serial communication, although some methods retain delays.
Valve positions are numbered 1 through 10. Syringe volumes are mL, flow rates
are mL/min, and WDR/INF mean withdrawal into/infusion out of the syringe.
"""


import time

if __package__:
    from .validation import finite_number
else:
    from validation import finite_number
import serial
from tqdm import tqdm
import re


class ViciActuator:
    """Operate a ten-position VICI valve using a serial connection.

    Construct with a port, select ports with move_to_position, and release the
    connection with disconnect. position records the most recently commanded port.
    """
    def __init__(self, port, name="Vici_Valve"):
        """Open port at 9600 baud and configure actuator mode AM3 and ten positions (NP10)."""
        self.name = name
        self.position = 0
        self.ser = serial.Serial(port, 9600, timeout=0.5)
        self.ser.write(b"AM3\r"); time.sleep(0.1)
        self.ser.write(b"NP10\r"); time.sleep(0.1)

    def move_to_position(self, position):
        """Command port 1 through 10 and update position after fixed settling delays.

        Return 0 and print a message for an invalid port; successful calls return None.
        The stored position is commanded state, not an independent position measurement.
        """
        if position not in range(1, 11):
            print(f"Only valve position from 1 to 10 are valid! {position} is invalid")
            return 0
        time.sleep(1)
        self.ser.write(f"GO{position}\r".encode())
        self.position = position
        time.sleep(1.5)

    def disconnect(self):
        """Close the valve serial connection."""
        self.ser.close()

class simViciValve:
    """Simulate the VICI position interface without opening a serial port.

    move_to_position retains the real driver's fixed waits and stores the selected port.
    """
    def __init__(self, name="simVici_Valve"):
        """Create a named simulated valve with initial position 0 (not yet selected)."""
        self.name = name
        self.position = 0

    def move_to_position(self, position):
        """Store port 1 through 10 after 2.5 seconds of simulated settling delays.

        Invalid ports print a message and return 0; success returns None.
        """
        if position not in range(1, 11):
            print(f"Only valve position from 1 to 10 are valid! {position} is invalid")
            return 0
        time.sleep(1)
        self.position = position
        time.sleep(1.5)

    def disconnect(self):
        """Print a simulated disconnection message; no serial resource is held."""
        print(f"ViciValve {self.name} disconnected!")

class AladdinPump:
    """Control an Aladdin syringe pump and track its commanded liquid inventory.

    Construct with a port, syringe diameter, and capacity. run() performs a
    blocking WDR/INF operation and polls cumulative DIS counters. volume is updated
    from the requested transfer before completion; it is not a live position sensor.
    """
    def __init__(self, port, diameter, max_vol=10, name="AladdinPump", initial_volume=0):
        """Open and configure the pump using syringe diameter in mm and volumes in mL.

        Validate initial_volume against max_vol, select mL units, and clear delivery
        counters. Serial settings are 9600 baud, 8N1, with a 0.5-second read timeout.
        """
        diameter = finite_number(diameter, label="Syringe diameter (mm)")
        self.name = name
        self.max_vol = finite_number(max_vol, label="Syringe capacity (mL)")
        self.volume = finite_number(initial_volume, label="Initial syringe volume (mL)")
        self.total_infused_ml = 0.0
        self.total_withdrawn_ml = 0.0
        self.last_dis_response = None
        self.dis_readings = []
        if not 0 <= self.volume <= self.max_vol:
            raise ValueError(
                f"Initial pump volume must be between 0 and {self.max_vol} ml, "
                f"got {self.volume} ml"
            )
        self.ser = serial.Serial(port, 9600, timeout=0.5, bytesize=8, parity="N", stopbits=1)
        self.ser.write(b"VOL ML\r")
        time.sleep(0.1)
        self.ser.write(f"DIA{diameter}\r".encode())
        time.sleep(0.1)
        self.ser.write(b"CLD\r")
        time.sleep(0.1)

    @property
    def position(self):
        """Read or assign the modeled syringe inventory in mL.

        Assignments must lie within [0, max_vol] and do not command physical motion.
        """
        return self.volume

    @position.setter
    def position(self, value):
        """Read or assign the modeled syringe inventory in mL.

        Assignments must lie within [0, max_vol] and do not command physical motion.
        """
        target_volume = finite_number(value, label="Syringe position (mL)")
        if not 0 <= target_volume <= self.max_vol:
            raise ValueError(
                f"Pump position must be between 0 and {self.max_vol} ml, "
                f"got {target_volume} ml"
            )
        self.volume = target_volume

    def _normalize_direction(self, direction):
        """Return uppercase WDR or INF, or None for an unsupported direction."""
        normalized = str(direction).upper()
        if normalized not in {"WDR", "INF"}:
            return None
        return normalized

    def _planned_volume(self, vol, direction):
        """Calculate the post-transfer mL inventory for a previously normalized direction."""
        if direction == "WDR":
            return self.volume + vol
        return self.volume - vol

    def can_run(self, vol, rate, direction):
        """Return (allowed, explanation) after checking volume, rate, direction, and capacity.

        vol is mL, rate is mL/min, and direction is WDR or INF. This check does not
        move the pump or mutate inventory; explanation is empty on success.
        """
        try:
            target_vol = finite_number(vol, label="Syringe transfer volume (mL)")
            target_rate = finite_number(rate, label="Syringe rate (mL/min)")
        except (TypeError, ValueError):
            return False, "Pump volume and rate must be finite numbers (not NaN or infinity)"

        normalized_direction = self._normalize_direction(direction)
        if normalized_direction is None:
            return False, f"Syringe pump direction must be 'WDR' or 'INF', got {direction!r}"
        if target_vol <= 0:
            return False, "Pump volume must be greater than 0 ml"
        if target_rate <= 0:
            return False, "Pump rate must be greater than 0 ml/min"

        planned_volume = self._planned_volume(target_vol, normalized_direction)
        if planned_volume > self.max_vol:
            return (
                False,
                f"{target_vol} ml would exceed pump capacity: "
                f"{self.volume} + {target_vol} = {planned_volume} ml "
                f"> {self.max_vol} ml",
            )
        if planned_volume < 0:
            return (
                False,
                f"{target_vol} ml would move below pump position 0: "
                f"{self.volume} - {target_vol} = {planned_volume} ml",
            )

        return True, ""

    def parse_dis_response(self, resp: bytes):
        """Parse an ASCII DIS response with optional STX/ETX delimiters.

        Return address, status, infused, withdrawn, and ML units. The expected payload
        is I<volume with two decimals>W<volume with two decimals>ML; a mismatched payload
        raises ValueError.
        """
        if resp.startswith(b"\x02"):
            resp = resp[1:]
        if resp.endswith(b"\x03"):
            resp = resp[:-1]
        text = resp.decode("ascii")
        address = text[:2]
        status = text[2]
        data = text[3:]
        m = re.fullmatch(r"I([0-9]+\.[0-9]{2})W([0-9]+\.[0-9]{2})ML", data)
        if not m:
            raise ValueError(f"Unexpected DIS response: {text!r}")

        infused = float(m.group(1))
        withdrawn = float(m.group(2))
        units = "ML"

        return {
            "address": address,
            "status": status,
            "infused": infused,
            "withdrawn": withdrawn,
            "units": units,
        }

    def update_dis_totals(self, resp: bytes):
        """Parse a DIS response, update cumulative mL counters/history, and return its fields.
        """
        dis_response = self.parse_dis_response(resp)
        self.total_infused_ml = dis_response["infused"]
        self.total_withdrawn_ml = dis_response["withdrawn"]
        self.last_dis_response = dis_response
        self.dis_readings.append(dis_response)
        return dis_response
    
    def send_cmd(self, command):
        """Send a serial command, read and print its response, and update totals for DIS.

        command excludes the terminating carriage return. This method returns None.
        """
        self.ser.reset_input_buffer()
        self.ser.write(f"{command}\r".encode())
        data = self.ser.read_until(b"\x03")
        print(repr(data))
        if str(command).upper() == "DIS":
            print(self.update_dis_totals(data))

    def run(self, vol, rate, direction):
        """Execute a blocking withdrawal or infusion of vol mL at rate mL/min.

        Validate inventory and direction through can_run, cap rate at 95 mL/min,
        issue the commands, and poll DIS counters during the estimated duration.
        Update stored volume before waiting. Rejected requests print a message and
        return 0; successful calls return None.
        """
        approved, message = self.can_run(vol, rate, direction)
        if not approved:
            print(message)
            return 0

        target_vol = finite_number(vol, label="Syringe transfer volume (mL)")
        safe_rate = min(finite_number(rate, label="Syringe rate (mL/min)"), 95.0) # catch faulty user values
        direction = self._normalize_direction(direction)

        cmds = [f"VOL{target_vol}", f"RAT{safe_rate} MM", f"DIR {direction}", "RUN"] # actual communication with pump
        # direction: WDR (withdraw into syringe) and INF (infuse out of syringe)
        for c in cmds:
            self.ser.write((c + "\r").encode())
            time.sleep(0.1)
            response = self.ser.read_until(b"\x03")

        # adjust object's values (even though not in real time)
        if direction == "WDR":
            self.volume += target_vol
        elif direction == "INF":
            self.volume -= target_vol

        duration_sec = (target_vol / safe_rate) * 60.0 # keeping track of pump's movement
        t_elapsed = 0
        step = 1.0 # update DIS counters every second
        while t_elapsed < duration_sec:
            self.ser.write(b"DIS\r")
            time.sleep(0.1)
            response = self.ser.read_until(b"\x03")
            self.update_dis_totals(response)
            actual_step = min(step, duration_sec - t_elapsed)
            t_elapsed += actual_step
            time.sleep(actual_step)

        # OPTIONAL progressbar for syringe movements. This output will be shown in a terminal
        # and won't be vsible in the GUI.

        # with tqdm(total=vol, desc=f"Pump {direction}", unit="mL", leave=False, 
        #           bar_format='{l_bar}{bar}| {n:.2f}/{total:.2f} mL') as pbar:
        #     step = 0.2; elapsed = 0
        #     while elapsed < duration_sec:
        #         time.sleep(step)
        #         elapsed += step
        #         pbar.update((safe_rate/60.0)*step)
        #     if duration_sec - elapsed > 0: time.sleep(duration_sec - elapsed)
        #     pbar.n = vol; pbar.refresh()
    
    def stop(self):
        """Send STP to halt the physical pump; stored partial-transfer inventory is not reconciled.
        """
        self.ser.write(b"STP\r")

    def disconnect(self):
        """Close the syringe pump serial connection without sending a stop command."""
        self.ser.close()

class simAladdinPump:
    """Simulate syringe inventory and command history without serial communication.

    Use run() with volumes in mL and rates in mL/min. simulate_time=False skips
    the progress delay for tests; the default models the nominal transfer duration.
    """
    def __init__(
        self,
        diameter,
        name="simAladdinPump",
        max_vol=10,
        initial_volume=0,
        simulate_time=True,
    ):
        """Store syringe diameter in mm, capacity and initial volume in mL, and timing mode.

        Reject an initial volume outside [0, max_vol]; no hardware connection is opened.
        """
        self.name = name
        self.volume = finite_number(initial_volume, label="Initial syringe volume (mL)")
        self.max_vol = finite_number(max_vol, label="Syringe capacity (mL)")
        self.diameter = finite_number(diameter, label="Syringe diameter (mm)")
        self.simulate_time = simulate_time
        self.command_history = []
        if not 0 <= self.volume <= self.max_vol:
            raise ValueError(
                f"Initial pump volume must be between 0 and {self.max_vol} ml, "
                f"got {self.volume} ml"
            )

    @property
    def position(self):
        """Read or assign the modeled syringe inventory in mL.

        Assignments must lie within [0, max_vol] and do not command physical motion.
        """
        return self.volume

    @position.setter
    def position(self, value):
        """Read or assign the modeled syringe inventory in mL.

        Assignments must lie within [0, max_vol] and do not command physical motion.
        """
        target_volume = finite_number(value, label="Syringe position (mL)")
        if not 0 <= target_volume <= self.max_vol:
            raise ValueError(
                f"Pump position must be between 0 and {self.max_vol} ml, "
                f"got {target_volume} ml"
            )
        self.volume = target_volume

    def _normalize_direction(self, direction):
        """Return uppercase WDR or INF, or None for an unsupported direction."""
        normalized = str(direction).upper()
        if normalized not in {"WDR", "INF"}:
            return None
        return normalized

    def _planned_volume(self, vol, direction):
        """Calculate the post-transfer mL inventory for a previously normalized direction."""
        if direction == "WDR":
            return self.volume + vol
        return self.volume - vol

    def can_run(self, vol, rate, direction):
        """Return (allowed, explanation) after checking volume, rate, direction, and capacity.

        vol is mL, rate is mL/min, and direction is WDR or INF. This check does not
        move the pump or mutate inventory; explanation is empty on success.
        """
        try:
            target_vol = finite_number(vol, label="Syringe transfer volume (mL)")
            target_rate = finite_number(rate, label="Syringe rate (mL/min)")
        except (TypeError, ValueError):
            return False, "Pump volume and rate must be finite numbers (not NaN or infinity)"

        normalized_direction = self._normalize_direction(direction)
        if normalized_direction is None:
            return False, f"Syringe pump direction must be 'WDR' or 'INF', got {direction!r}"
        if target_vol <= 0:
            return False, "Pump volume must be greater than 0 ml"
        if target_rate <= 0:
            return False, "Pump rate must be greater than 0 ml/min"

        planned_volume = self._planned_volume(target_vol, normalized_direction)
        if planned_volume > self.max_vol:
            return (
                False,
                f"{target_vol} ml would exceed pump capacity: "
                f"{self.volume} + {target_vol} = {planned_volume} ml "
                f"> {self.max_vol} ml",
            )
        if planned_volume < 0:
            return (
                False,
                f"{target_vol} ml would move below pump position 0: "
                f"{self.volume} - {target_vol} = {planned_volume} ml",
            )

        return True, ""

    def run(self, vol, rate, direction):
        """Validate and record a simulated WDR/INF transfer, updating volume immediately.

        vol is mL; rate is mL/min and capped at 95. Return 0 for rejected requests,
        1 when timing is disabled, or None after the simulated progress wait.
        """
        approved, message = self.can_run(vol, rate, direction)
        if not approved:
            print(message)
            return 0

        target_vol = finite_number(vol, label="Syringe transfer volume (mL)")
        safe_rate = min(finite_number(rate, label="Syringe rate (mL/min)"), 95.0) # catch faulty user values
        direction = self._normalize_direction(direction)
        cmds = [f"VOL{target_vol}", f"RAT{safe_rate} MM", f"DIR {direction}", "RUN"]
        self.command_history.extend(cmds)
        # direction: WDR (withdraw into syringe) and INF (infuse out of syringe)
        if direction == "WDR":
            self.volume = self.volume + target_vol
        elif direction == "INF":
            self.volume = self.volume - target_vol
        
        duration_sec = (target_vol / safe_rate) * 60.0 # keeping track of pump's movement
        if not self.simulate_time:
            return 1

        with tqdm(total=target_vol, desc=f"Pump {direction}", unit="mL", leave=False, 
                  bar_format='{l_bar}{bar}| {n:.2f}/{total:.2f} mL') as pbar:
            step = 0.2; elapsed = 0
            while elapsed < duration_sec:
                actual_step = min(step, duration_sec - elapsed)
                time.sleep(actual_step)
                elapsed += actual_step
                step = actual_step
                pbar.update((safe_rate/60.0)*step)
            if duration_sec - elapsed > 0: time.sleep(duration_sec - elapsed)
            pbar.n = target_vol; pbar.refresh()
    
    def stop(self):
        """Print a stop message; this simulation does not interrupt an ongoing run() wait."""
        print("Pump stopped")

    def disconnect(self):
        """Print a simulated disconnection message without changing pump inventory."""
        print(f"Pump {self.name} disconnected!")

if __name__ == "__main__":
    # example of simple command usage for a syringe pump and a valve
    valve1 = simViciValve("valve1")
    alpump = simAladdinPump(26, "Alpump", 60, 50)

    valve1.move_to_position(1)
    alpump.run(10, 50, "WDR")
    valve1.move_to_position(2)
    alpump.run(10, 50, "INF")