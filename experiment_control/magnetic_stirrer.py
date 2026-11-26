"""Serial control and in-memory simulation of an IKA heating magnetic stirrer.

IkaLabDevice opens a serial connection on construction; simIkaLabDevice provides
the corresponding interface without hardware. Temperatures are degrees Celsius,
rotation rates are rpm, and timeout/polling arguments are seconds. Simulated
targets are reached immediately and do not model thermal or mechanical dynamics.
"""


import math
import time

if __package__:
    from .validation import finite_number
else:
    from validation import finite_number

import serial

class IkaLabDevice:
    """Control an IKA hotplate through its NAMUR serial command interface.

    Construct with a serial port such as COM3, then call start_heating or
    start_stirring. Measurement properties perform serial reads; heating/stirring
    properties report locally tracked command state. close() releases the port.
    """
    NAMUR = {
        'IN_PV': 'IN_PV_{x}',
        'IN_SP': 'IN_SP_{x}',
        'OUT_SP': 'OUT_SP_{x} {val}',
        'START': 'START_{x}',
        'STOP': 'STOP_{x}',
    }
    HEATER_CHANNEL = 1
    HOTPLATE_SENSOR_CHANNEL = 2
    VISCOSITY_TREND_CHANNEL = 5
    STIRRER_CHANNEL = 4
    READ_ERROR_VALUE = -999.0

    def __init__(self, port, name = "IKA_hotplate"):
        """Open port at 9600 baud, 7 data bits, even parity, and a 0.5-second read timeout.

        name labels the device; construction initializes local activation flags only.
        """
        self.ser = serial.Serial(port, 9600, timeout=0.5, parity=serial.PARITY_EVEN, bytesize=7, stopbits=1)
        self.name = name
        self._heating = False
        self._stirring = False

    def get_value(self, channel):
        """Read a NAMUR process-value channel as float; return -999.0 on response parsing failure.

        Use the channel constants for probe/plate temperatures, speed, or viscosity trend.
        """
        self.ser.write((self.NAMUR['IN_PV'].format(x=channel) + "\r\n").encode())
        try:
            resp = self.ser.read_until(b'\r').decode().strip()
            return float(''.join(c for c in resp if c.isdigit() or c == '.' or c == '-'))
        except: return -999.0

    def get_target(self, channel):
        """Read a NAMUR setpoint channel as float; return -999.0 on response parsing failure.
        """
        self.ser.write((self.NAMUR['IN_SP'].format(x=channel) + "\r\n").encode())
        try:
            resp = self.ser.read_until(b'\r').decode().strip()
            return float(''.join(c for c in resp if c.isdigit() or c == '.' or c == '-'))
        except: return -999.0

    def set_target(self, channel, val):
        """Send a finite setpoint for channel, in degrees Celsius or rpm as appropriate."""
        val = finite_number(val, label="Hotplate setpoint")
        self.ser.write((self.NAMUR['OUT_SP'].format(x=channel, val=val) + "\r\n").encode())

    def set_state(self, func, state):
        """Send START or STOP for a NAMUR function channel according to the Boolean state."""
        cmd = self.NAMUR['START' if state else 'STOP'].format(x=func)
        self.ser.write((cmd + "\r\n").encode())

    def start_heating(self, temp):
        """Set temp in degrees Celsius, enable heating, and update the local heating flag."""
        self.set_target(self.HEATER_CHANNEL, temp)
        self.set_state(self.HEATER_CHANNEL, True)
        self._heating = True

    def stop_heating(self):
        """Send the heater stop command and clear the local heating flag."""
        self.set_state(self.HEATER_CHANNEL, False)
        self._heating = False

    def start_stirring(self, rpm):
        """Set the rotation target in rpm, enable stirring, and update the local stirring flag.
        """
        self.set_target(self.STIRRER_CHANNEL, rpm)
        self.set_state(self.STIRRER_CHANNEL, True)
        self._stirring = True

    def stop_stirring(self):
        """Send the stirrer stop command and clear the local stirring flag."""
        self.set_state(self.STIRRER_CHANNEL, False)
        self._stirring = False

    def _wait_for_value(
        self,
        value_reader,
        target,
        tolerance,
        timeout,
        poll_interval,
        value_name,
        start_action,
    ):
        """Run start_action and poll value_reader until within tolerance of target.

        Return the first valid value in range, ignoring the read-error sentinel.
        Timeout and polling intervals are seconds; timeout=None has no deadline.
        Invalid settings raise ValueError and expiry raises TimeoutError. This method
        does not stop heating or stirring when the wait ends.
        """
        target = float(target)
        tolerance = float(tolerance)
        poll_interval = float(poll_interval)

        if not math.isfinite(target):
            raise ValueError(f"Target {value_name} must be a finite number")
        if not math.isfinite(tolerance) or tolerance < 0:
            raise ValueError("Tolerance must be a finite number greater than or equal to 0")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("Poll interval must be a finite number greater than 0")
        if timeout is not None:
            timeout = float(timeout)
            if not math.isfinite(timeout) or timeout < 0:
                raise ValueError("Timeout must be None or a finite number greater than or equal to 0")

        start_action()
        started_at = time.monotonic()
        last_value = self.READ_ERROR_VALUE

        while True:
            current_value = float(value_reader())
            if math.isfinite(current_value) and current_value != self.READ_ERROR_VALUE:
                last_value = current_value
                if abs(current_value - target) <= tolerance:
                    return current_value

            elapsed = time.monotonic() - started_at
            if timeout is not None and elapsed >= timeout:
                raise TimeoutError(
                    f"{self.name}: target {value_name} {target} was not reached "
                    f"within {timeout:g} s (last valid value: {last_value})"
                )

            sleep_time = poll_interval
            if timeout is not None:
                sleep_time = min(sleep_time, max(0.0, timeout - elapsed))
            time.sleep(sleep_time)

    def wait_for_temperature(
        self,
        target_temp=0,
        tolerance=1,
        timeout=None,
        poll_interval=1,
    ):
        """Start heating and return the first probe reading within tolerance of target_temp.

        Temperature and tolerance are degrees Celsius; timeout and poll_interval are
        seconds. None disables the timeout. Expiry raises TimeoutError without stopping
        heating; reaching the range does not establish sustained thermal stability.
        """
        return self._wait_for_value(
            lambda: self.probe_temperature,
            target_temp,
            tolerance,
            timeout,
            poll_interval,
            "temperature",
            lambda: self.start_heating(target_temp),
        )

    def wait_for_stir(
        self,
        target_rpm=None,
        tolerance=50,
        timeout=None,
        poll_interval=1,
    ):
        """Start stirring and return the first speed within tolerance rpm of target_rpm.

        A target is required. timeout and poll_interval are seconds; None disables
        the timeout. Expiry raises TimeoutError without stopping stirring.
        """
        if target_rpm is None:
            raise ValueError("Target RPM must be specified")
        return self._wait_for_value(
            lambda: self.stir_rate,
            target_rpm,
            tolerance,
            timeout,
            poll_interval,
            "stir rate",
            lambda: self.start_stirring(target_rpm),
        )

    @property
    def probe_temperature(self):
        """Return the external probe temperature in degrees Celsius."""
        return self.get_value(self.HEATER_CHANNEL)

    @property
    def hotplate_sensor_temperature(self):
        """Return the internal hotplate sensor temperature in degrees Celsius."""
        return self.get_value(self.HOTPLATE_SENSOR_CHANNEL)

    @property
    def target_temperature(self):
        """Return the heater setpoint in degrees Celsius."""
        return self.get_target(self.HEATER_CHANNEL)

    @property
    def stir_rate(self):
        """Return the measured stirring rate in rpm."""
        return self.get_value(self.STIRRER_CHANNEL)

    @property
    def target_stir_rate(self):
        """Return the stirring setpoint in rpm."""
        return self.get_target(self.STIRRER_CHANNEL)

    @property
    def viscosity_trend(self):
        """Return the device viscosity-trend indicator in percent, not absolute viscosity."""
        return self.get_value(self.VISCOSITY_TREND_CHANNEL)

    @property
    def heating(self):
        """Return the locally tracked heating activation flag."""
        return self._heating

    @property
    def stirring(self):
        """Return the locally tracked stirring activation flag."""
        return self._stirring

    def close(self):
        """Close the serial connection; this method does not send heater or stirrer stop commands.
        """
        self.ser.close()

    def disconnect(self):
        """Release the serial connection by calling close()."""
        self.close()

class simIkaLabDevice:
    """Provide an in-memory hotplate substitute with immediate target changes.

    Use the same heating, stirring, and measurement interface as IkaLabDevice.
    command_history records simulated commands; no serial port is opened and no
    physical temperature equilibration is modeled.
    """
    HEATER_CHANNEL = IkaLabDevice.HEATER_CHANNEL
    HOTPLATE_SENSOR_CHANNEL = IkaLabDevice.HOTPLATE_SENSOR_CHANNEL
    VISCOSITY_TREND_CHANNEL = IkaLabDevice.VISCOSITY_TREND_CHANNEL
    STIRRER_CHANNEL = IkaLabDevice.STIRRER_CHANNEL

    def __init__(
        self,
        name="simIKA_hotplate",
        initial_temperature=20.0,
        initial_stir_rate=0.0,
        viscosity_trend=0.0,
    ):
        """Initialize simulated temperature in degrees Celsius, speed in rpm, and viscosity trend.

        Initial positive speed sets the stirring flag; heating starts disabled.
        """
        self.name = name
        self._probe_temperature = finite_number(initial_temperature, label="Hotplate initial_temperature")
        self._hotplate_sensor_temperature = finite_number(initial_temperature, label="Hotplate initial_temperature")
        self._target_temperature = finite_number(initial_temperature, label="Hotplate initial_temperature")
        self._stir_rate = finite_number(initial_stir_rate, label="Hotplate initial_stir_rate")
        self._target_stir_rate = finite_number(initial_stir_rate, label="Hotplate initial_stir_rate")
        self._viscosity_trend = finite_number(viscosity_trend, label="Hotplate viscosity_trend")
        self._heating = False
        self._stirring = initial_stir_rate > 0
        self.command_history = []

    def get_value(self, channel):
        """Return a simulated process value for channel, or -999.0 for an unsupported channel.
        """
        if channel == self.HEATER_CHANNEL:
            return self._probe_temperature
        if channel == self.HOTPLATE_SENSOR_CHANNEL:
            return self._hotplate_sensor_temperature
        if channel == self.STIRRER_CHANNEL:
            return self._stir_rate
        if channel == self.VISCOSITY_TREND_CHANNEL:
            return self._viscosity_trend
        return -999.0

    def get_target(self, channel):
        """Return the simulated heater/stirrer setpoint, or -999.0 for an unsupported channel.
        """
        if channel == self.HEATER_CHANNEL:
            return self._target_temperature
        if channel == self.STIRRER_CHANNEL:
            return self._target_stir_rate
        return -999.0

    def set_target(self, channel, val):
        """Set a simulated target and record OUT_SP; reject unsupported channels.

        Temperature readings change immediately. Measured rpm follows its target only
        when stirring is enabled.
        """
        target = finite_number(val, label="Hotplate val")
        if channel == self.HEATER_CHANNEL:
            self._target_temperature = target
            self._probe_temperature = target
            self._hotplate_sensor_temperature = target
        elif channel == self.STIRRER_CHANNEL:
            self._target_stir_rate = target
            if self._stirring:
                self._stir_rate = target
        else:
            raise ValueError(f"Unsupported IKA channel: {channel}")
        self.command_history.append(("OUT_SP", channel, target))

    def set_state(self, func, state):
        """Enable or disable a simulated heater/stirrer channel and append its command history.

        Stopping stirring sets measured speed to zero. Unsupported channels raise ValueError.
        """
        target_state = bool(state)
        if func == self.HEATER_CHANNEL:
            self._heating = target_state
        elif func == self.STIRRER_CHANNEL:
            self._stirring = target_state
            self._stir_rate = self._target_stir_rate if target_state else 0.0
        else:
            raise ValueError(f"Unsupported IKA function: {func}")
        self.command_history.append(("START" if target_state else "STOP", func))

    def start_heating(self, temp):
        """Set the simulated temperature in degrees Celsius and mark heating enabled."""
        self.set_target(self.HEATER_CHANNEL, temp)
        self.set_state(self.HEATER_CHANNEL, True)

    def stop_heating(self):
        """Disable simulated heating without changing the stored temperature."""
        self.set_state(self.HEATER_CHANNEL, False)

    def start_stirring(self, rpm):
        """Convert rpm to a positive integer and enable simulated stirring at that rate."""
        target_rpm = int(rpm)
        if target_rpm <= 0:
            raise ValueError("Stirring rpm must be greater than 0")
        self.set_target(self.STIRRER_CHANNEL, target_rpm)
        self.set_state(self.STIRRER_CHANNEL, True)

    def stop_stirring(self):
        """Disable simulated stirring and set the measured speed to zero."""
        self.set_state(self.STIRRER_CHANNEL, False)

    def wait_for_temperature(
        self,
        target_temp=0,
        tolerance=1,
        timeout=180,
        poll_interval=1,
    ):
        """Set target_temp and immediately return the simulated probe temperature.

        Tolerance, timeout, and poll_interval are accepted for API compatibility and
        are not used to delay or validate thermal settling.
        """
        self.start_heating(target_temp)
        return self.probe_temperature

    def wait_for_stir(
        self,
        target_rpm=None,
        tolerance=50,
        timeout=30,
        poll_interval=1,
    ):
        """Start at target_rpm and immediately return simulated speed.

        A target is required; tolerance, timeout, and poll_interval are compatibility
        arguments with no timing effect.
        """
        if target_rpm is None:
            raise ValueError("Target RPM must be specified")
        self.start_stirring(int(target_rpm))
        return self.stir_rate

    def wait_until_temperature_stable(self, time_out=3600):
        """Return True immediately; time_out is unused because thermal stability is not modeled.
        """
        return True

    @property
    def probe_temperature(self):
        """Return the external probe temperature in degrees Celsius."""
        return self.get_value(self.HEATER_CHANNEL)

    @property
    def hotplate_sensor_temperature(self):
        """Return the internal hotplate sensor temperature in degrees Celsius."""
        return self.get_value(self.HOTPLATE_SENSOR_CHANNEL)

    @property
    def target_temperature(self):
        """Return the heater setpoint in degrees Celsius."""
        return self.get_target(self.HEATER_CHANNEL)

    @property
    def stir_rate(self):
        """Return the measured stirring rate in rpm."""
        return self.get_value(self.STIRRER_CHANNEL)

    @property
    def target_stir_rate(self):
        """Return the stirring setpoint in rpm."""
        return self.get_target(self.STIRRER_CHANNEL)

    @property
    def viscosity_trend(self):
        """Return the device viscosity-trend indicator in percent, not absolute viscosity."""
        return self.get_value(self.VISCOSITY_TREND_CHANNEL)

    @property
    def heating(self):
        """Return the locally tracked heating activation flag."""
        return self._heating

    @property
    def stirring(self):
        """Return the locally tracked stirring activation flag."""
        return self._stirring

    def close(self):
        """Append a CLOSE history entry; no physical resource needs to be released."""
        self.command_history.append(("CLOSE",))

    def disconnect(self):
        """Record simulated closure through close()."""
        self.close()

def main():
    """Run an interactive hardware demonstration on COM3.

    User prompts trigger stirring and heating commands on a real IkaLabDevice.
    """
    hotplate = IkaLabDevice("COM3", "testplate")
    input("start stirring")
    hotplate.start_stirring(220)
    input("stop stirring")
    hotplate.stop_stirring()
    input("start heaing")
    hotplate.start_heating(20)
    input("stop heating")
    hotplate.stop_heating()
    measurement_values = [hotplate.probe_temperature, hotplate.hotplate_sensor_temperature,
                  hotplate.heating, hotplate.stirring,
                  hotplate.viscosity_trend]
    print(measurement_values)

if __name__ == "__main__":
    main()
