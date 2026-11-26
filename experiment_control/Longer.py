"""Serial protocol support and simulation for Longer peristaltic pumps.

Open a serial port with OpenPort, pass the returned serial object to PUMP,
and use Set_speed/Stop for direct operation. variable_rpm_thread provides
background circulation control. Speeds are rpm; fixed durations are seconds,
whereas variable-rpm and alternating-direction timers are hours.

Original LONGER class by Bofeng; reduced and adapted by T. W. Ryll.
Legacy method names are retained for compatibility with existing experiments.
"""



import serial
import time

if __package__:
    from .validation import finite_number
else:
    from validation import finite_number
from binascii import unhexlify
import threading
import sys
import glob
import codecs


STRGLO=""
BOOL=True

leng_WJ = int('0x06',16)

W = int('0x57',16)
J = int('0x4a',16)

PH_0 = int('0x00',16) # Placeholder 0x00

CW = int('0x01',16)
CCW = int('0x00',16)
ON = int('0x01',16)
OFF = int('0x00',16)


def get_serial_ports():
    """Probe candidate serial ports and return the names that can be opened.

    Support Windows, Linux/Cygwin, and macOS; raise EnvironmentError elsewhere.
    Each probe briefly opens and closes the candidate port.
    """
    if sys.platform.startswith('win'):
        ports = ['COM%s' % (i + 1) for i in range(256)]
    elif sys.platform.startswith('linux') or sys.platform.startswith('cygwin'):
        # this excludes your current terminal "/dev/tty"
        ports = glob.glob('/dev/tty[A-Za-z]*')
    elif sys.platform.startswith('darwin'):
        ports = glob.glob('/dev/tty.*')
    else:
        raise EnvironmentError('Unsupported platform')

    serial_ports = []
    for port in ports:
        try:
            s = serial.Serial(port)
            s.close()
            serial_ports.append(port)
        except (OSError, serial.SerialException):
            pass
    return serial_ports

def OpenPort(portx, bps=1200, timeout=0):
    """Open a Longer serial connection and return (serial object, True).

    Configure the requested baud rate, timeout in seconds, 8-bit data, even
    parity, and software flow control. Connection failures raise
    ConnectionRefusedError with the original exception retained as the cause.
    Invalid serial settings retain their ValueError; no reader thread is started.
    """
    try:
        ser = serial.Serial(
            portx, bps, timeout=timeout,
            parity=serial.PARITY_EVEN,
            stopbits=serial.STOPBITS_ONE,
            bytesize=serial.EIGHTBITS,
            xonxoff=True,
            dsrdtr=False,
        )
    except (OSError, serial.SerialException) as exc:
        raise ConnectionRefusedError(f"Serial port {portx!r} cannot be opened: {exc}") from exc
    if not ser.is_open:
        ser.close()
        raise ConnectionRefusedError(f"Serial port {portx!r} is not open")
    return ser, True

def OpenPort_S():
    """Discover ports, open them with Longer settings, and return their serial objects.

    This helper prints status and leaves the returned connections open for callers
    to close; failures inherit OpenPort behavior.
    """
    Ports_list_opened = []
    ports_list = get_serial_ports()
    print(f'Find {len(ports_list)} ports, try to open these ports')
    i = 0
    for port in ports_list:
        ser, ret = OpenPort(port, bps=1200, timeout=1)
        Ports_list_opened.append(ser)
        print(f'Find Port: {ser.name} now is open: {ret}')
        i = i + 1
    return Ports_list_opened

def ReadData(ser, wait_time=5):
    """Run the legacy polling reader against an open serial object.

    Update global STRGLO while BOOL remains true and return after wait_time data
    iterations. The counter advances only when data arrive, so wait_time is not
    a wall-clock timeout. The decoding path performs multiple reads and retains
    known diagnostic limitations; this helper is not started by OpenPort.
    """
    global STRGLO, BOOL
    t = 0  # set a time_var to read data after sending
    while BOOL:
        if ser.in_waiting:
            raw_data = ser.read(ser.in_waiting)  # Read and decode the data into a string
            STRGLO = codecs.decode(raw_data.hex(), "hex")
            '''
            if len(raw_data) % 2 != 0:  # Check if the length is odd
                raw_data = '0' + raw_data  # Add a leading zero to make it even-length

            STRGLO = codecs.decode(raw_data, "hex")  # Decode the hexadecimal string
            #STRGLO = codecs.decode('0' + STRGLO, 'hex_codec')'''
            decode_hex = codecs.getdecoder("hex_codec")
            STRGLO = decode_hex(ser.read(ser.in_waiting))
            time.sleep(1)
            t = t + 1
            if t > (wait_time - 1):
                return STRGLO


class PUMP:
    """Control a Longer peristaltic pump through an already-open serial object.

    Construct with the device address and initial state, then call Set_speed and
    Stop. For circulation, use variable_rpm_thread and its pause/resume/stop
    methods. Protocol helpers construct hexadecimal command packets internally.
    """
    def __init__(self, serial, Addr=1, Speed=0, CW=True, ON=False, name="Longer-Pump"):
        """Store the open serial connection, address, rpm, direction, and activation state.

        CW=True means clockwise. Initialize worker-control events without sending
        a command; name is a human-readable device label.
        """
        self.serial = serial  # serial class
        self.Speed = Speed  # int
        self.Addr = Addr  # int
        self.CW = CW
        self.ON = ON
        self.name = name
        # variables for timed execution of commands
        self.thread = None
        self.stop_event = threading.Event()
        self.resume_event = threading.Event()
        self.resume_event.set()  # Initially set to allow actions
        self.variable_rpm_worker = None
        self.variable_rpm_stop_event = threading.Event()
        self.variable_rpm_resume_event = threading.Event()
        self.variable_rpm_resume_event.set()
        self.variable_rpm_speed = None
        self.variable_rpm_direction = self.CW

    @property
    def variable_rpm_active(self):
        """Return whether the variable-speed circulation worker is alive."""
        return self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive()

    @property
    def variable_rpm_paused(self):
        """Return whether an active circulation worker has its resume event cleared."""
        return self.variable_rpm_active and not self.variable_rpm_resume_event.is_set()

    def start_thread(self, timer="Keep"):
        """Start or release the legacy pumping worker for timer seconds or Keep indefinitely.

        The worker calls Set_speed with its method defaults; use variable_rpm_thread
        for the supported configurable circulation sequence.
        """
        if timer != "Keep":
            finite_number(timer, label="timer")
            if timer <= 0:
                raise ValueError("timer must be greater than zero")
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.resume_event.set()  # Ensure the resume event is set
            self.thread = threading.Thread(target=self.pump_thread, kwargs={"timer":timer})
            self.thread.start()
        elif self.thread.is_alive():
            self.stop_event.clear()
            self.resume_event.set()

    def stop_thread(self):
        """Request shutdown, release a paused worker, and wait for it to finish.

        The worker checks stop_event after waking, before issuing a run command.
        Calling this method from the worker itself does not attempt a self-join.
        """
        self.stop_event.set()
        self.resume_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join()
        self.Stop()

    def pause_thread(self):
        """Request that the legacy pumping worker pause at its next control check."""
        self.resume_event.clear()

    def resume_thread(self):
        """Release the legacy pumping worker's pause event."""
        self.resume_event.set()

    def pump_thread(self, timer="Keep"):
        """Run the legacy pump worker for active seconds or Keep indefinitely.

        Pause stops rotation and suspends the remaining-time countdown. A stop
        request wakes paused waits and is checked before restarting rotation.
        Set_speed uses its default settings on start/resume; Stop runs on exit.
        """
        remaining = None if timer == "Keep" else finite_number(timer, label="timer")
        if remaining is not None and remaining <= 0:
            raise ValueError("timer must be greater than zero")
        try:
            self.resume_event.wait()
            if self.stop_event.is_set():
                return
            self.Set_speed()
            while remaining is None or remaining > 0:
                if self.stop_event.is_set():
                    return
                if not self.resume_event.is_set():
                    self.Stop()
                    self.resume_event.wait()
                    if self.stop_event.is_set():
                        return
                    self.Set_speed()
                interval = 1.0 if remaining is None else min(1.0, remaining)
                if self.stop_event.wait(interval):
                    return
                if remaining is not None:
                    remaining -= interval
        finally:
            self.Stop()

    def PDU_FCX(self, PDU, Speed):
        """Return a hexadecimal XOR checksum for protocol data and an optional speed.

        PDU is a list of command-byte integers; Speed is the encoded speed value or
        None. The high-speed branch mutates the supplied PDU list.
        """
        fcx = 0
        if Speed == None:
            PDU_ = PDU[:]
            for byte in PDU_:
                fcx = fcx ^ byte
            return hex(fcx)

        if Speed < 256:
            PDU_ = PDU[:]
            PDU_.insert(5, Speed)
            for byte in PDU_:
                fcx = fcx ^ byte
            return hex(fcx)

        else:
            SPD_1 = '0' + hex(Speed)[2]
            SPD_2 = hex(Speed)[3:5]
            SPD_1 = int(SPD_1, 16)
            SPD_2 = int(SPD_2, 16)
            PDU.copy().pop(5)
            PDU.pop(4)
            for byte in PDU:
                fcx = fcx ^ byte
            fcx = fcx ^ SPD_1 ^ SPD_2
            return hex(fcx)

    def get_speed_hex(self, Speed):
        """Encode Speed into the legacy hexadecimal representation used by packet assembly.

        Return a string or list of strings depending on the speed range and escaping case.
        """
        if Speed > 255:
            SPD_1 = '0x0' + hex(Speed)[2]
            SPD_2 = '0x' + hex(Speed)[3:5]
            hex_spd = [SPD_1, SPD_2]

        elif Speed == 232:
            hex_spd = [hex(Speed), hex(PH_0).replace('x', 'x0')]
        elif Speed < 16:
            hex_spd = [hex(Speed).replace('x', 'x0')]
        else:
            hex_spd = hex(Speed)
        return hex_spd

    def get_full_command(self, *PDU, FCX, Speed, hex_spd):
        """Assemble protocol bytes, speed encoding, and XOR checksum into a hexadecimal string.

        PDU supplies integer command bytes, FCX is the checksum string, and hex_spd
        comes from get_speed_hex. The result is converted to bytes before serial write.
        """
        bf_byte = ['0xe9']  # E9 as command_flag. No need to change but only works for LONGER PUMP
        if Speed == None and hex_spd == None:
            for byte in PDU:
                if len(hex(byte)) < 4:
                    hex_byte = hex(byte)
                    hex_byte = hex_byte.replace('0x', '0x0')
                    bf_byte.append(hex_byte)

                else:
                    hex_byte = hex(byte)
                    bf_byte.append(hex_byte)

            if len(FCX) < 4:  # special situation for CRC only in 1 Byte
                FCX = FCX.replace('0x', '0x0')

            bf_byte.append(FCX)

            command_str = str(bf_byte)
            command_str = command_str.replace('[', '').replace(']', '')
            command_str = command_str.replace('0x', '').replace(', ', '').replace("''", '').replace("'", '')
            return command_str

        if Speed > 255:  # speed_hex will be 3 byte after set more than 255,
                        # these 3 byte have to be divided into 2byte + 2byte
            for byte in PDU:
                if len(hex(byte)) < 4:
                    hex_byte = hex(byte)
                    hex_byte = hex_byte.replace('0x', '0x0')
                    bf_byte.append(hex_byte)

                else:
                    hex_byte = hex(byte)
                    bf_byte.append(hex_byte)

            if len(FCX) < 4:
                FCX = FCX.replace('0x', '0x0')

            bf_byte.append(FCX)
            bf_byte.insert(5, hex_spd)

            command_str = str(bf_byte)
            command_str = command_str.replace('[', '').replace(']', '')
            command_str = command_str.replace('0x', '').replace(', ', '').replace("''", '').replace("'", '')

        else:  # normal situation here
            for byte in PDU:
                if len(hex(byte)) < 4:
                    hex_byte = hex(byte)
                    hex_byte = hex_byte.replace('0x', '0x0')
                    bf_byte.append(hex_byte)

                else:
                    hex_byte = hex(byte)
                    bf_byte.append(hex_byte)

            if len(FCX) < 4:
                FCX = FCX.replace('0x', '0x0')

            bf_byte.append(FCX)
            bf_byte.insert(6, hex_spd)

            command_str = str(bf_byte)
            command_str = command_str.replace('[', '').replace(']', '')
            command_str = command_str.replace('0x', '').replace(', ', '').replace("''", '').replace("'", '')
        return command_str

    def disconnect(self):
        """Stop circulation and pumping, disable the global reader flag, and close the port.
        """
        self.stop_variable_rpm()
        self.Stop()
        global BOOL
        BOOL = False
        self.serial.close()

    def Stop(self):
        """Send the pump stop packet and clear the local ON flag."""
        Addr = self.Addr
        CW = self.CW
        Speed = 999 # set to anything between 0 and 999 to store in hardware
        # e.g. speed you want to use in manual mode; skips physical adjustments
        PDU = [Addr, leng_WJ, W, J, PH_0, OFF, CW]
        hex_spd = self.get_speed_hex(Speed)
        FCX = self.PDU_FCX(PDU, Speed)
        cmd = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
        self.serial.write(unhexlify(cmd))
        self.ON = False
    

    def Set_speed(self, Duration="Keep", Speed=50, ON=True, CW=True):
        """Send rotation rate, direction, and activation settings to the pump.

        Speed must be 1 through 999 rpm; CW=True is clockwise and ON=True enables
        rotation. Duration="Keep" sends once and returns; a numeric duration blocks
        for that many seconds before sending the legacy follow-up packet. Invalid
        speed raises ValueError before state changes or serial writes. Prefer Stop() for an explicit shutdown.
        """
        if Speed is None:
            raise ValueError("Speed cannot be None")
        speed_value = finite_number(Speed, label="Pump speed (rpm)")
        if not speed_value.is_integer() or not 1 <= speed_value <= 999:
            raise ValueError("Pump speed must be an integer from 1 to 999 rpm")
        if Duration != "Keep":
            Duration = finite_number(Duration, label="Pump duration (s)")
            if Duration < 0:
                raise ValueError("Pump duration must be nonnegative or 'Keep'")
        Speed = int(speed_value)
        self.Speed = Speed
        
        if ON is not None:
            self.ON = ON
        else:
            ON = self.ON
        if CW is not None:
            self.CW = CW
        else:
            CW = self.CW
        Addr = self.Addr

        if ON == True and CW == True:
            PDU = [Addr, leng_WJ, W, J, PH_0, ON, CW]
        elif ON == False and CW == False:
            PDU = [Addr, leng_WJ, W, J, PH_0, OFF, CCW]
        elif ON == True and CW == False:
            PDU = [Addr, leng_WJ, W, J, PH_0, ON, CCW]
        else:
            PDU = [Addr, leng_WJ, W, J, PH_0, OFF, CW]
        
        hex_spd = self.get_speed_hex(Speed)
        FCX = self.PDU_FCX(PDU, Speed)
        cmd = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
        
        if str(Duration) == "Keep": # sends command once and goes along in code
            #print("Duration == 'Keep'")
            self.serial.write(unhexlify(cmd))
            #print(f'pump Nr. {Addr} is running through serial port {self.serial.name}')
            
        else: # PDU[-1] to control direction PDU[-2] to control switch.
              # setting different conditions manually to confirm that it will work
            if PDU[-1] == True and PDU[-2] == False: 
                self.serial.write(unhexlify(cmd))
                time.sleep(Duration)
                ON = int('0x01',16)
                PDU = [Addr, leng_WJ, W, J, PH_0, ON, CW]
                FCX = self.PDU_FCX(PDU, Speed)
                cmd_ = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
                self.serial.write(unhexlify(cmd_))
                self.ON = False
                
            elif PDU[-1] == True and PDU[-2] == True:
                self.serial.write(unhexlify(cmd))
                time.sleep(Duration)
                PDU = [Addr, leng_WJ, W, J, PH_0, OFF, CW]
                FCX = self.PDU_FCX(PDU, Speed)
                cmd_ = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
                self.serial.write(unhexlify(cmd_))
                self.ON = False
                
            elif PDU[-1] == False and PDU[-2] == False:
                self.serial.write(unhexlify(cmd))
                time.sleep(Duration)
                ON = int('0x01',16)
                PDU = [Addr, leng_WJ, W, J, PH_0, ON, CW]
                FCX = self.PDU_FCX(PDU, Speed)
                cmd_ = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
                self.serial.write(unhexlify(cmd_))
                self.ON = False
                
            elif PDU[-1] == False and PDU[-2] == True:
                self.serial.write(unhexlify(cmd))
                time.sleep(Duration)
                PDU = [Addr, leng_WJ, W, J, PH_0, OFF, CW]
                FCX = self.PDU_FCX(PDU, Speed)
                cmd_ = self.get_full_command(*PDU, FCX=FCX, Speed=Speed, hex_spd=hex_spd)
                self.serial.write(unhexlify(cmd_))
                self.ON = False
            else:
                return 0
    
    
    def variable_rpm_thread(self, direction=True, timer=1/60, time_step_long=60, time_step_short=10, speed_max=999,
                            speed_min=499, speed_step=100):
        """Replace any existing circulation worker and start a variable-speed thread.

        direction=True is clockwise; timer is hours. time_step_long is the maximum-
        speed plateau in seconds, time_step_short is each ramp interval in seconds,
        and speed_max/min/step are rpm. See variable_rpm for the blocking sequence.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step_long, label="time_step_long")
        if time_step_long <= 0:
            raise ValueError("time_step_long must be greater than zero")
        finite_number(time_step_short, label="time_step_short")
        if time_step_short <= 0:
            raise ValueError("time_step_short must be greater than zero")
        finite_number(speed_max, label="speed_max")
        if speed_max <= 0:
            raise ValueError("speed_max must be greater than zero")
        finite_number(speed_min, label="speed_min")
        if speed_min <= 0:
            raise ValueError("speed_min must be greater than zero")
        finite_number(speed_step, label="speed_step")
        if speed_step <= 0:
            raise ValueError("speed_step must be greater than zero")
        if speed_min > speed_max:
            raise ValueError("speed_min cannot exceed speed_max")
        if self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive():
            self.stop_variable_rpm()

        self.variable_rpm_stop_event.clear()
        self.variable_rpm_resume_event.set()
        self.variable_rpm_worker = threading.Thread(
            target=self.variable_rpm,
            kwargs={
                "direction": direction,
                "timer": timer,
                "time_step_long": time_step_long,
                "time_step_short": time_step_short,
                "speed_max": speed_max,
                "speed_min": speed_min,
                "speed_step": speed_step,
            },
        )
        self.variable_rpm_worker.start()

    def pause_variable_rpm(self):
        """Clear the circulation resume event and stop pump rotation immediately."""
        self.variable_rpm_resume_event.clear()
        self.Stop()

    def resume_variable_rpm(self):
        """Release the circulation pause event; the worker restores its current speed."""
        self.variable_rpm_resume_event.set()

    def stop_variable_rpm(self):
        """Signal stop, release a paused worker, stop rotation, and join the circulation thread.
        """
        self.variable_rpm_stop_event.set()
        self.variable_rpm_resume_event.set()
        self.Stop()
        if self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive():
            self.variable_rpm_worker.join()
        self.variable_rpm_worker = None
        self.variable_rpm_speed = None

    def _wait_with_variable_rpm_controls(self, seconds):
        """Wait up to seconds while handling circulation pause, resume, and stop.

        Return False on cancellation and True otherwise. The deadline uses wall-clock
        time, so a pause consumes the remaining interval.
        """
        end_time = time.time() + seconds
        while time.time() < end_time:
            if self.variable_rpm_stop_event.is_set():
                self.Stop()
                return False
            if not self.variable_rpm_resume_event.is_set():
                self.Stop()
                self.variable_rpm_resume_event.wait()
                if self.variable_rpm_stop_event.is_set():
                    self.Stop()
                    return False
                if self.variable_rpm_speed is not None:
                    self.Set_speed(Duration='Keep', Speed=self.variable_rpm_speed, CW=self.variable_rpm_direction)
            time.sleep(min(0.2, max(end_time - time.time(), 0)))
        return not self.variable_rpm_stop_event.is_set()

    def variable_rpm(self, direction=True, timer=1/60, time_step_long=60, time_step_short=10,
                    speed_max=999, speed_min=499, speed_step=100):
        """Run a blocking cycle of high-speed plateaus and descending/ascending rpm steps.

        direction=True means clockwise; timer is hours, time_step_long and
        time_step_short are seconds, and speed_max/min/step are rpm. Use
        variable_rpm_thread for background execution. Control events support
        pause/resume/stop; rotation is stopped on exit. Duration is checked between
        intervals and includes paused time.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step_long, label="time_step_long")
        if time_step_long <= 0:
            raise ValueError("time_step_long must be greater than zero")
        finite_number(time_step_short, label="time_step_short")
        if time_step_short <= 0:
            raise ValueError("time_step_short must be greater than zero")
        finite_number(speed_max, label="speed_max")
        if speed_max <= 0:
            raise ValueError("speed_max must be greater than zero")
        finite_number(speed_min, label="speed_min")
        if speed_min <= 0:
            raise ValueError("speed_min must be greater than zero")
        finite_number(speed_step, label="speed_step")
        if speed_step <= 0:
            raise ValueError("speed_step must be greater than zero")
        if speed_min > speed_max:
            raise ValueError("speed_min cannot exceed speed_max")
        start_time = time.time()
        elapsed = 0
        action_speed = speed_max

        try:
            while elapsed < timer * 3600 and not self.variable_rpm_stop_event.is_set():
            # long duration of highest speed
                self.variable_rpm_speed = action_speed
                self.variable_rpm_direction = direction
                self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                elapsed = time.time() - start_time
                if not self._wait_with_variable_rpm_controls(time_step_long):
                    return
                elapsed = time.time() - start_time
                if elapsed >= timer * 3600:
                    return
                action_speed -= speed_step
                # decreasing speed in short time
                while action_speed > speed_min and not self.variable_rpm_stop_event.is_set():
                    self.variable_rpm_speed = action_speed
                    self.variable_rpm_direction = direction
                    self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                    if not self._wait_with_variable_rpm_controls(time_step_short):
                        return
                    elapsed = time.time() - start_time
                    if elapsed >= timer * 3600:
                        return
                    action_speed -= speed_step
                # increasing speed in short time
                while action_speed < speed_max and not self.variable_rpm_stop_event.is_set():
                    self.variable_rpm_speed = action_speed
                    self.variable_rpm_direction = direction
                    self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                    if not self._wait_with_variable_rpm_controls(time_step_short):
                        return
                    elapsed = time.time() - start_time
                    if elapsed >= timer * 3600:
                        return
                    action_speed += speed_step
                action_speed = speed_max
        finally:
            self.Stop()
            self.variable_rpm_worker = None
            self.variable_rpm_speed = None

    def back_and_forth(self, timer=1/60, time_step=60, Speed=999):
        """Run the legacy blocking sequence alternating clockwise and counterclockwise motion.

        timer is hours, time_step is seconds, and Speed is rpm. The sequence waits
        for ON after each timed command and checks the legacy Speed==111 exit
        sentinel. It can remain waiting with ON=False; it is not the circulation
        worker used by the command layer.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step, label="time_step")
        if time_step <= 0:
            raise ValueError("time_step must be greater than zero")
        finite_number(Speed, label="Speed")
        if Speed <= 0:
            raise ValueError("Speed must be greater than zero")
        start_time = time.time()
        elapsed = 0

        while elapsed < timer * 3600:
            self.Set_speed(Duration=time_step, Speed=Speed, CW=True)
            elapsed = time.time() - start_time
            while not self.ON:
                    time.sleep(5)
            if self.Speed == 111 or (elapsed >= timer * 3600):
                return
            
            self.Set_speed(Duration=time_step, Speed=Speed, CW=False)
            while not self.ON:
                    time.sleep(5)
            if self.Speed == 111 or (elapsed >= timer * 3600):
                return


class simPUMP:
    """Provide an in-memory substitute for the Longer pump interface.

    Store speed, direction, and activation flags, and support circulation workers
    without serial communication. Fixed-duration Set_speed calls use a five-second
    delay regardless of their requested duration.
    """
    def __init__(self, name):
        """Initialize a named simulated pump with rotation disabled and worker-control events.
        """
        self.name = name
        self.ON = False
        self.Speed = 0
        self.CW = True
        self.CCW = False
        self.variable_rpm_worker = None
        self.variable_rpm_stop_event = threading.Event()
        self.variable_rpm_resume_event = threading.Event()
        self.variable_rpm_resume_event.set()
        self.variable_rpm_speed = None
        self.variable_rpm_direction = self.CW

    @property
    def variable_rpm_active(self):
        """Return whether the variable-speed circulation worker is alive."""
        return self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive()

    @property
    def variable_rpm_paused(self):
        """Return whether an active circulation worker has its resume event cleared."""
        return self.variable_rpm_active and not self.variable_rpm_resume_event.is_set()

    def disconnect(self):
        """Stop the simulated circulation worker and print a disconnection message."""
        self.stop_variable_rpm()
        self.Stop()
        print(f"Pump {self.name} disconnected!")

    def Stop(self):
        """Set simulated speed to zero and clear the ON flag."""
        self.Speed = 0
        self.ON = False
    
    def Set_speed(self, Duration="Keep", Speed=None, ON=True, CW=True):
        """Store and print a simulated speed, activation flag, and direction.

        Speed must be 1 through 999 rpm. Duration="Keep" returns immediately; any
        other Duration sleeps five seconds and then clears ON. This method does not
        model physical delivery or honor the requested finite duration.
        """
        if Speed is None:
            raise ValueError("Speed cannot be None")
        speed_value = finite_number(Speed, label="Pump speed (rpm)")
        if not speed_value.is_integer() or not 1 <= speed_value <= 999:
            raise ValueError("Pump speed must be an integer from 1 to 999 rpm")
        if Duration != "Keep":
            Duration = finite_number(Duration, label="Pump duration (s)")
            if Duration < 0:
                raise ValueError("Pump duration must be nonnegative or 'Keep'")
        Speed = int(speed_value)
        self.Speed = Speed
        
        if ON is not None:
            self.ON = ON
        else:
            ON = self.ON
        if CW is not None:
            self.CW = CW
        else:
            CW = self.CW
        print(f"pumping {CW} at {Speed} rpm for: {Duration}")
        if Duration != "Keep":
            #time.sleep(Duration) # Duration
            time.sleep(5)
            self.ON = False

    def variable_rpm_thread(self, direction, timer, time_step_long, time_step_short, speed_max, speed_min, speed_step):
        """Replace any existing circulation worker and start a variable-speed thread.

        direction=True is clockwise; timer is hours. time_step_long is the maximum-
        speed plateau in seconds, time_step_short is each ramp interval in seconds,
        and speed_max/min/step are rpm. See variable_rpm for the blocking sequence.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step_long, label="time_step_long")
        if time_step_long <= 0:
            raise ValueError("time_step_long must be greater than zero")
        finite_number(time_step_short, label="time_step_short")
        if time_step_short <= 0:
            raise ValueError("time_step_short must be greater than zero")
        finite_number(speed_max, label="speed_max")
        if speed_max <= 0:
            raise ValueError("speed_max must be greater than zero")
        finite_number(speed_min, label="speed_min")
        if speed_min <= 0:
            raise ValueError("speed_min must be greater than zero")
        finite_number(speed_step, label="speed_step")
        if speed_step <= 0:
            raise ValueError("speed_step must be greater than zero")
        if speed_min > speed_max:
            raise ValueError("speed_min cannot exceed speed_max")
        if self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive():
            self.stop_variable_rpm()

        self.variable_rpm_stop_event.clear()
        self.variable_rpm_resume_event.set()
        self.variable_rpm_worker = threading.Thread(target=self.variable_rpm, kwargs={
        "direction": direction, "timer": timer, "time_step_long": time_step_long, "time_step_short": time_step_short, "speed_max": speed_max,
        "speed_min": speed_min, "speed_step": speed_step})
        self.variable_rpm_worker.start()

    def pause_variable_rpm(self):
        """Clear the circulation resume event and stop pump rotation immediately."""
        self.variable_rpm_resume_event.clear()
        self.Stop()

    def resume_variable_rpm(self):
        """Release the circulation pause event; the worker restores its current speed."""
        self.variable_rpm_resume_event.set()

    def stop_variable_rpm(self):
        """Signal stop, release a paused worker, stop rotation, and join the circulation thread.
        """
        self.variable_rpm_stop_event.set()
        self.variable_rpm_resume_event.set()
        self.Stop()
        if self.variable_rpm_worker is not None and self.variable_rpm_worker.is_alive():
            self.variable_rpm_worker.join()
        self.variable_rpm_worker = None
        self.variable_rpm_speed = None

    def _wait_with_variable_rpm_controls(self, seconds):
        """Wait up to seconds while handling circulation pause, resume, and stop.

        Return False on cancellation and True otherwise. The deadline uses wall-clock
        time, so a pause consumes the remaining interval.
        """
        end_time = time.time() + seconds
        while time.time() < end_time:
            if self.variable_rpm_stop_event.is_set():
                self.Stop()
                return False
            if not self.variable_rpm_resume_event.is_set():
                self.Stop()
                self.variable_rpm_resume_event.wait()
                if self.variable_rpm_stop_event.is_set():
                    self.Stop()
                    return False
                if self.variable_rpm_speed is not None:
                    self.Set_speed(Duration='Keep', Speed=self.variable_rpm_speed, CW=self.variable_rpm_direction)
            time.sleep(min(0.2, max(end_time - time.time(), 0)))
        return not self.variable_rpm_stop_event.is_set()

    def variable_rpm(self, direction=True, timer=1/60, time_step_long=60,
                    time_step_short=10, speed_max=999, speed_min=499, speed_step=100):
        """Run a blocking cycle of high-speed plateaus and descending/ascending rpm steps.

        direction=True means clockwise; timer is hours, time_step_long and
        time_step_short are seconds, and speed_max/min/step are rpm. Use
        variable_rpm_thread for background execution. Control events support
        pause/resume/stop; rotation is stopped on exit. Duration is checked between
        intervals and includes paused time.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step_long, label="time_step_long")
        if time_step_long <= 0:
            raise ValueError("time_step_long must be greater than zero")
        finite_number(time_step_short, label="time_step_short")
        if time_step_short <= 0:
            raise ValueError("time_step_short must be greater than zero")
        finite_number(speed_max, label="speed_max")
        if speed_max <= 0:
            raise ValueError("speed_max must be greater than zero")
        finite_number(speed_min, label="speed_min")
        if speed_min <= 0:
            raise ValueError("speed_min must be greater than zero")
        finite_number(speed_step, label="speed_step")
        if speed_step <= 0:
            raise ValueError("speed_step must be greater than zero")
        if speed_min > speed_max:
            raise ValueError("speed_min cannot exceed speed_max")
        start_time = time.time()
        elapsed = 0
        action_speed = speed_max

        try:
            while elapsed < timer * 3600 and not self.variable_rpm_stop_event.is_set():
            # long duration of highest speed
                self.variable_rpm_speed = action_speed
                self.variable_rpm_direction = direction
                self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                elapsed = time.time() - start_time
                if not self._wait_with_variable_rpm_controls(time_step_long):
                    return
                elapsed = time.time() - start_time
                if elapsed >= timer * 3600:
                    return
                action_speed -= speed_step
                # decreasing speed in short time
                while action_speed > speed_min and not self.variable_rpm_stop_event.is_set():
                    self.variable_rpm_speed = action_speed
                    self.variable_rpm_direction = direction
                    self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                    if not self._wait_with_variable_rpm_controls(time_step_short):
                        return
                    elapsed = time.time() - start_time
                    if elapsed >= timer * 3600:
                        return
                    action_speed -= speed_step
                # increasing speed in short time
                while action_speed < speed_max and not self.variable_rpm_stop_event.is_set():
                    self.variable_rpm_speed = action_speed
                    self.variable_rpm_direction = direction
                    self.Set_speed(Duration='Keep', Speed=action_speed, CW=direction)
                    if not self._wait_with_variable_rpm_controls(time_step_short):
                        return
                    elapsed = time.time() - start_time
                    if elapsed >= timer * 3600:
                        return
                    action_speed += speed_step
                action_speed = speed_max
        finally:
            self.Stop()
            self.variable_rpm_worker = None
            self.variable_rpm_speed = None

    def back_and_forth(self, timer=1/60, time_step=60, Speed=999):
        """Run the legacy blocking sequence alternating clockwise and counterclockwise motion.

        timer is hours, time_step is seconds, and Speed is rpm. The sequence waits
        for ON after each timed command and checks the legacy Speed==111 exit
        sentinel. It can remain waiting with ON=False; it is not the circulation
        worker used by the command layer.
        """
        finite_number(timer, label="timer")
        if timer <= 0:
            raise ValueError("timer must be greater than zero")
        finite_number(time_step, label="time_step")
        if time_step <= 0:
            raise ValueError("time_step must be greater than zero")
        finite_number(Speed, label="Speed")
        if Speed <= 0:
            raise ValueError("Speed must be greater than zero")
        start_time = time.time()
        elapsed = 0

        while elapsed < timer * 3600:
            self.Set_speed(Duration=time_step, Speed=Speed, CW=True)
            elapsed = time.time() - start_time
            while not self.ON:
                    time.sleep(5)
            if self.Speed == 111 or (elapsed >= timer * 3600):
                return
            
            self.Set_speed(Duration=time_step, Speed=Speed, CW=False)
            while not self.ON:
                    time.sleep(5)
            if self.Speed == 111 or (elapsed >= timer * 3600):
                return


class DummyFunction:
    """Provide a diagnostic object whose missing attributes become printing callables.

    Use only to inspect method invocations; it is not a serial-port implementation.
    """
    def __getattr__(self, name):
        """Return a callable that prints the requested attribute name and supplied arguments.
        """
        def method(*args, **kwargs):
            """Print captured method name, positional arguments, and keyword arguments; return None.
            """
            print(f"Function '{name}' called with args: {args} and kwargs: {kwargs}")
        return method

if __name__ == "__main__":
    # example of simple command usage for a given pump
    port_params = OpenPort(DummyFunction())
    test_pump = PUMP(serial=port_params[0], Addr=1, Speed=55, CW=True, ON=True)

    variable = 'y'
    while True:
        variable = input("Enter 'a' to start, 'r' to resume, 'p' to pause, 's' to stop:\n").strip().lower()

        if variable == 'r':
            test_pump.resume_thread()
            #test_pump.Set_speed()
        elif variable == 'p':
            test_pump.pause_thread()
            #test_pump.Stop()
        elif variable == 's':
            test_pump.stop_thread()
            #test_pump.Stop()
        elif variable == 'a':
            test_pump.start_thread(timer="Keep")
            #test_pump.Set_speed()
        else:
            print("end, wrong input")
            test_pump.disconnect()
            break
