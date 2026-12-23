.. _stage_configuration:

======
Stages
======

**navigate** supports flexible stage configurations across different microscope
modalities. Stages can be configured per modality or shared across modalities, and
multiple manufacturers can be combined in a single system.

.. note::
    You can map software axes to specific hardware axes in the configuration file. For
    example, software ``x``, ``y``, ``z``, and ``f`` can be mapped to hardware axes
    ``M``, ``Y``, ``X``, and ``Z``, respectively:

    .. code-block:: yaml

        axes: [x, y, z, f]
        axes_mapping: [M, Y, X, Z]

.. _stage_motion_units:

Velocity and acceleration by controller
---------------------------------------

Use :ref:`Stage Velocity <stage_velocity_settings>` to change motion settings
for ordinary moves. Check the units in each row. Controller support depends
on the connected model and firmware.

To restrict the speeds an operator can apply, enter an :guilabel:`Allowed
Velocity Range` for each axis and select :guilabel:`Save Limits`. Choose
values for the specific stage and mounted load. Changes take effect
immediately in the popup. **navigate** stores these ranges under the
microscope's ``stage`` section in ``configuration.yaml``. The following
numbers illustrate the format only.

.. code-block:: yaml

   stage:
     x_velocity_min: 0.25
     x_velocity_max: 1.5
     y_velocity_min: 0.25
     y_velocity_max: 1.5

Use positive numbers with the minimum no greater than the maximum. Repeat
for each microscope that shares a controller. Leave out a key to remove
that bound. Choose keys by :ref:`logical axis <software_configuration_stages>`.
For a shared speed, use the axis with the editable field. These limits apply
to the popup. They do not reprogram hardware limits or change scan routines.
The popup uses the tighter of the configured and known device bounds.
If either configured bound is missing, a confirmation is required for
physical speed changes. A controller may accept speeds beyond the mechanical
capability of the loaded stage.

* **ASI Tiger, MS2000 and MFC2000** use
  `SPEED <https://docs.asiimaging.com/commands/speed>`_ for maximum velocity
  and `ACCEL <https://docs.asiimaging.com/commands/accel>`_ for the time in
  whole milliseconds to reach that speed. A longer ramp gives gentler starts and
  stops. Changing speed with the same ramp time changes the acceleration
  rate. Joystick speed is separate. When available, the
  `INFO report <https://docs.asiimaging.com/commands/info>`_ provides
  the speed increment and active limit switches. The popup uses a maximum
  already measured at startup when available. It never writes an excessive
  speed to discover a maximum. If the controller reports a busy motor,
  wait for it to stop before trying again. To preserve current tuning on
  connection, set ``apply_default_settings: false`` in the ASI hardware entry.
* **Zaber** uses mm/s and mm/s² for linear axes and degrees/s and degrees/s²
  for Theta. The driver uses ``maxspeed`` and ``motion.accelonly`` in the
  `ASCII protocol <https://www.zaber.com/protocol-manual>`_. Older controllers
  with only ``accel`` change deceleration too. Changing acceleration can
  invalidate an :ref:`approved servo profile <zaber_servo_profiles>` and block
  motion and acquisition. Record the original value first. Restore it to
  recover the profile, or validate the new settings before approving a new one.
* **Physik Instrumente** uses the
  `GCS commands <https://www.physikinstrumente.com/en/?downloadEnded=1&downloadFileUid=1309&downloadUid=1445&type=5600>`_
  ``VEL`` and ``ACC`` where supported.
  Linear axes use mm/s and mm/s². Rotary axes use degrees/s and degrees/s².
* **Newport**
  `ESP302 <https://www.newport.com/medias/sys_master/images/images/h22/hae/9540544725022/EDH0414En1012-ESP302-Programmer-s-Manual-.pdf>`_
  and `CONEX-CC <https://www.newport.com/medias/sys_master/npresources/h42/h17/9954514534430/CONEX-CC%20-%20Controller%20Documentation/CONEX-CC-Controller-Documentation.pdf>`_
  use the active ``VA`` and ``AC`` settings.
  ESP302 units depend on the axis configuration. **navigate** leaves the
  controller's configured ceilings unchanged.
* **Sutter** `MP-285 <https://www.sutter.com/hubfs/WEB%20-%20Manuals/MP-285_RefMan.pdf>`_
  has one speed in µm/s for all mapped axes. Edit it on
  the row labeled with the shared axes. Enter a whole number. The current
  resolution is preserved. Acceleration is unavailable. If a write fails,
  **navigate** checks the speed again. A blank field means it could not
  confirm the speed and resolution. Select :guilabel:`Refresh` before retrying.
* **Thorlabs KIM001 and KST101** use Windows drivers that cannot confirm
  whether the reported settings and motor status are current. The Stage
  Velocity fields stay disabled for these drivers. Position controls remain
  available.
* **Thorlabs KINESIS (Serial)** accepts whole numbers in the controller's
  native velocity and acceleration units. See the
  `Thorlabs protocol guide <https://punchout.thorlabs.com/Software/Motion%20Control/APT_Communications_Protocol.pdf>`_
  for device-specific conversions. The position scale alone does not
  convert these units.
* **NI analog outputs and Mad City Labs Nano-Drive** use position commands
  without adjustable velocity or acceleration in these drivers. Virtual
  stages keep simulated settings in memory and move instantaneously.

------------------

Applied Scientific Instrumentation
----------------------------------

Tiger Controller
~~~~~~~~~~~~~~~~


The ASI `Tiger Controller <https://www.asiimaging.com/controllers/tiger-controller/>`_
is a multi-purpose controller for ASI stages, filter wheels, dichroic sliders,
and more. We communicate with Tiger Controllers via a serial port. It is recommended that you
first establish communication with the device using `ASI provided software <https://asiimaging.com/docs/products/tiger>`_.

.. note::

    **navigate** has been tested with the following versions of the ASI's Tiger
    Controller software:

    - Tiger Controller 2.2.0.

.. note::
    Some users have reported intermittent connection issues at random intervals when
    used with Coherent OBIS lasers. These issues, and how to address them, are discussed
    in the :ref:`communication challenges <obis_tiger_connection>` section.

.. warning::
    If you are using the FTP-2000 stage, do not change the F stage axis. This
    will differentially drive the two vertical posts, causing them to torque and
    potentially damage one another.

.. tip::
    ASI stages include a configuration option, ``feedback_alignment``, which
    corresponds to the `Tiger Controller AA Command <https://asiimaging.com/docs/commands/aalign>`_.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: ASI
                  serial_number: 001
                  axes: [x, y, z, theta, f]
                  axes_mapping: [X, Y, Z, M, F]
                  feedback_alignment: [90, 90, 90, 5, 90]
                  volts_per_micron: 0.0
                  min: 0.0
                  max: 1.0
                  controllername:
                  stages:
                  refmode:
                  port: COM12
                  baudrate: 115200
                  timeout: 0.25
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

.. _asi_tiger_serial_piezo:

Serial ADEPT focus piezo
^^^^^^^^^^^^^^^^^^^^^^^^

An ADEPT piezo can use the existing ``ASI`` stage driver. Query ``WHO`` and
``BU X`` to identify the piezo axis before configuring it. On an FTP-equipped
controller, physical ``F`` may be the slave of ``Z``; the logical focus axis
``f`` in **navigate** must instead map to the actual piezo axis, such as ``P``.

For a controller reporting ``P`` as a 150 micrometer piezo with limits of
-0.075 to +0.075 mm, the relevant settings are:

.. code-block:: yaml

    stage:
      hardware:
        - type: ASI
          serial_number: '0001'
          port: /dev/serial/by-id/REPLACE_WITH_CONTROLLER_ID
          baudrate: 115200
          timeout: 1
          axes: [f]
          axes_mapping: [P]
          apply_default_settings: false
      f_min: -75.0
      f_max: 75.0
      f_step: 1.0
      f_offset: 0.0

For axes on the same Tiger, extend this entry's ``axes`` and ``axes_mapping``
lists; use separate entries for other stage devices. Set the saved experiment's
F jog step to 1 micrometer as well; an existing experiment can override the
configuration default. A complete example with a real Quest 2 camera, Tiger XYZ
and ADEPT focus, and simulated theta/auxiliaries is available as
:download:`configuration_orca_quest2_tiger_piezo.yaml </05_reference/implementations/configurations/configuration_orca_quest2_tiger_piezo.yaml>`.

Confirm ``PM P?`` reports 0 (controller input, closed loop), ``PR P?`` reports
3 (150 micrometers), and ``UM P?`` reports 10000 units/mm. The existing driver
uses 0.1 micrometer position units. Read the actual limits using ``SL P?`` and
``SU P?``; their units are mm. ``apply_default_settings: false`` preserves
controller tuning instead of applying motor alignment, accuracy, backlash,
and speed defaults. Use card-addressed ``4PZINFO`` for diagnostics when the
piezo is on card 4; the shorter ``PZI`` form requires newer communication
firmware. See the `ASI piezo documentation <https://docs.asiimaging.com/products/piezo_portal>`_.

.. note::

    Validate settling before autofocus or acquisition after a focus move.
    For piezos, the controller's ``WT`` timer determines how long it reports
    busy after applying the commanded voltage. A zero wait does not establish
    that the piezo has settled. See
    `ASI WAIT documentation <https://docs.asiimaging.com/commands/wait>`_.
    The current shared driver also stops waiting after its default 1.75-second
    timeout without reporting a timeout failure. Readback tests alone do not
    validate physical travel or settling. Choose autofocus ranges within the
    available travel; the generic 500-micrometer coarse range is too large here.

-----------------

MFC2000
~~~~~~~


.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: MFC2000
                  serial_number: 001
                  axes: [x, y, z, theta, f]
                  axes_mapping: [A, B, C, D, E]
                  feedback_alignment: [90, 90, 90, 5, 90]
                  volts_per_micron: 0.0
                  min: 0.0
                  max: 1.0
                  controllername:
                  stages:
                  refmode:
                  port: COM12
                  baudrate: 9600
                  timeout: 0.25
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

-----------------

MS2000
~~~~~~~

.. note::

    On Windows, **navigate** configures serial buffer sizes for MS2000
    communication. On Linux/macOS this tuning step is skipped for compatibility.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: MS2000
                  serial_number: 001
                  axes: [x, y, z, theta, f]
                  axes_mapping: [A, B, C, D, E]
                  feedback_alignment: [90, 90, 90, 5, 90]
                  volts_per_micron: 0.0
                  min: 0.0
                  max: 1.0
                  controllername:
                  stages:
                  refmode:
                  port: COM12
                  baudrate: 9600
                  timeout: 0.25
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

------------------

Sutter Instruments
------------------

MP-285
~~~~~~

The `Sutter MP-285 <https://www.sutter.com/MICROMANIPULATION/mp285.html>`_ communicates
via serial port and is quite particular. We have done our best to ensure the
communication is stable, but occasionally the stage will send or receive an extra
character, throwing off communication. In this case, the MP-285's screen will be
covered in 0s, 1s or look garbled. If this happens, simply turn off the software,
power cycle the stage, and press the "MOVE" button on the MP-285 controller once. When
the software is restarted, it should work.

.. tip::

  Sometimes the Coherent Connection software messes with the MP-285 serial
  communication if it is connected to the lasers.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: MP285
                  serial_number: 001
                  axes: [x, y, z]
                  axes_mapping: [x, y, z]
                  feedback_alignment:
                  volts_per_micron: 0.0
                  min: 0.0
                  max: 25000
                  controllername:
                  stages:
                  refmode:
                  port: COM1
                  baudrate: 9600
                  timeout: 0.25
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

-----------------

Physik Instrumente
------------------

These stages are controlled by `PI <https://www.pi-usa.us/en/>`_'s own
`Python code <https://pypi.org/project/PIPython/>`_.

.. note::

    **navigate** has been tested with the following versions of the Physik
    Instrumente software and drivers:

    - PIMikroMove: 2.36.1.0
    - PI_GCS2_DLL: 3.22.0.0

.. note::
    PI stages require a special ``hardware`` option in the configuration.yaml file, ``refmode``,
    which corresponds to how the PI stage chooses to self-reference. Options are:

    * ``REF``
    * ``FRF``
    * ``MNL``
    * ``FNL``
    * ``MPL``
    * ``FPL``
    * ``" "`` - An empty string can be provided if no stage referencing mode is needed.

    These are PI's GCS commands, and the correct reference mode for your stage should be found by
    launching PIMikroMove, which comes with your stage and can be downloaded
    `here <https://www.pi-usa.us/en/products/controllers-drivers-motion-control-software/motion-control-software>`_.
    Stage names (e.g. ``L-509.20DG10``) can also be found in PIMikroMove or on a label on the side of your stage.

.. note::
    PI stages require the ``stages`` entry in the ``hardware`` section of
    ``configuration.yaml``. This entry specifies the stage motor name
    assigned to each controller axis. Stage motor names (for example,
    ``L-509.20DG10``) can be found in PI software.
    The stage motor names must be listed in the same order as the axes
    reported by PI software: the first stage motor name corresponds to axis
    1, the second to axis 2, the third to axis 3, and so on.
    For example, if PI software reports axis 1 = ``L-509.20DG10``, axis 2 =
    ``L-509.40DG10``, and axis 3 = ``M-060.DG``, then the ``stages`` entry
    should begin as:
    ``L-509.20DG10 L-509.40DG10 M-060.DG``


-----------------

C-884
~~~~~

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: PI
                  serial_number: 119060508
                  axes: [x, y, z, theta, f]
                  axes_mapping: [1, 2, 3, 4, 5]
                  feedback_alignment:
                  volts_per_micron: 0.0
                  min:
                  max:
                  controllername: C-884
                  stages: L-509.20DG10 L-509.40DG10 L-509.20DG10 M-060.DG M-406.4PD NOSTAGE
                  refmode: FRF FRF FRF FRF FRF FRF
                  port:
                  baudrate:
                  timeout:
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

-----------------

E-709
~~~~~

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: PI
                  serial_number: 119060508
                  axes: [x, y, z, theta, f]
                  axes_mapping: [1, 2, 3, 4, 5]
                  feedback_alignment:
                  volts_per_micron: 0.0
                  min:
                  max:
                  controllername: E-709
                  stages: L-509.20DG10 L-509.40DG10 L-509.20DG10 M-060.DG M-406.4PD NOSTAGE
                  refmode: FRF FRF FRF FRF FRF FRF
                  port:
                  baudrate:
                  timeout:
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

------------------

Thorlabs
--------

KIM001
~~~~~~
**navigate** supports the `KIM001 <https://www.thorlabs.com/thorproduct
.cfm?partnumber=KIM001>`_ controller. However, this device shows significant
hysteresis, and thus we do not recommend it for precise positioning tasks (e.g.,
autofocusing). It serves as a cost-effective solution for manual, user-driven
positioning.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: KIM001
                  serial_number: 74000375
                  axes: [f]
                  axes_mapping: [1]
                  feedback_alignment:
                  volts_per_micron: 0.0
                  min:
                  max:
                  controllername:
                  stages:
                  refmode:
                  port:
                  baudrate:
                  timeout:
              joystick_axes: [f]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

-----------------

KST101
~~~~~~

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: KST101
                  serial_number: 26001318
                  axes: [f]
                  axes_mapping: [1]
                  feedback_alignment:
                  device_units_per_mm: 20000000/9.957067
                  volts_per_micron: 0.0
                  min: 0
                  max: 25
                  controllername:
                  stages:
                  refmode:
                  port:
                  baudrate:
                  timeout:
              joystick_axes: [f]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

-----------------

KINESIS (Serial)
~~~~~~~~~~~~~~~~

This mode supports Thorlabs Kinesis stepper communication through
``pylablib`` using a serial device path (for example ``/dev/ttyUSB1`` on Linux).

Install the optional KINESIS dependency extra before using this stage:

.. code-block:: bash

    pip install "navigate-micro[kinesis]"

.. note::

    ``steps_per_um`` is the preferred scale parameter for KINESIS stages.
    If omitted, **navigate** falls back to ``device_units_per_mm``.

.. note::

    The current KINESIS implementation assumes a single Kinesis stage connected
    through one serial device path.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: KINESIS
                  serial_number: /dev/ttyUSB1
                  axes: [f]
                  axes_mapping: [1]
                  steps_per_um: 2008.623
                  min: 0
                  max: 25
              joystick_axes: [f]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

--------------

.. _galvo_stage:

National Instruments
--------------------

We sometimes control position via a galvo or piezo with no software API.
In this case, we treat a standard galvo mirror or piezo as a stage axis. We control the
"stage" via voltages sent to the galvo or piezo. The ``volts_per_micron`` setting
allows the user to pass an equation that converts position in microns ``X``, which is
passed from the software stage controls, to a voltage. Note that we use
``GalvoNIStage`` whether or not the device is a galvo or a piezo since the logic is
identical. The voltage signal is delivered via the data acquisition card specified in the
``axes_mapping`` entry.

.. note::

    The parameters ``distance_threshold`` and ``settle_duration_ms`` are used to provide
    a settle time for large moves. if the move is larger than the ``distance_threshold``,
    then a wait duration of ``settle_duration_ms`` is used to allow the stage to settle
    before the image is acquired.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: GalvoNIStage
                  serial_number: 001
                  axes: [Z]
                  axes_mapping: [PCI6738/ao6]
                  volts_per_micron: 0.05*x
                  min: 0.0
                  max: 1.0
                  distance_threshold: 5
                  settle_duration_ms: 5
                  controllername:
                  stages:
                  refmode:
                  port:
                  baudrate: 0
              joystick_axes: [f]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|

----------------


Newport
-------
Newport offers motion control solutions for various applications in microscopy. Our software supports two Newport stage controllers that provide accurate positioning capabilities.

Conex Controller
~~~~~~~~~~~~~~~~

The Newport Conex Controller series offers compact, integrated motion control solutions that come pre-wired with dedicated controllers for quick, out-of-the-box operation. While the Conex series offers four `different controller types with various drive technologies <https://www.newport.com/c/controller-&-stage-kits>`_, we have used it to drive a `TRA6CC <https://www.newport.com/p/TRA6CC>`_ (Linear Actuator, DC Servo, 6 mm Travel, TRA6CC and CONEX-CC Controller) connected to a `M-SV-0.5 <https://www.newport.com/p/M-SV-0.5>`_ adjustable width slit that is positioned conjugate to the back pupil of the illumination objective. This setup allows precise and automated control of the illumination numerical aperture.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  name: slit
                  type: conex.ConexStage
                  serial_number: 126
                  port: COM4
                  axes: [S]
                  axes_mapping: [S]
                      s_min: -10000.0
                      s_max: 10000.0
                      s_offset: 0.0

|

--------------

ESP302 Motion Controller Controller
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The Newport `ESP302 Motion Controller <https://www.newport.com/f/esp30x-3-axis-dc-and-stepper-motion-controller>`_ is a versatile, 1-, 2-, or 3-axis motion controller that provides precise positioning capabilities for a wide range of Newport stages.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  name: delay_stage
                  type: newport.NewportStage
                  serial_number: 127
                  axes: [theta]
                  axes_mapping: [1]
                  port: "192.168.1.90"
                  baudrate: 5001
                  timeout: 5.0

|

---------------

.. _zaber_stages:

Zaber Stages
------------

**navigate** supports Zaber ASCII controllers through the optional
`Zaber Motion Library <https://software.zaber.com/motion-library/>`_. The stage
driver uses the standard movement, stop, software-limit, and position-monitoring
interfaces. Multiple microscope definitions can share one serial connection.

Install the dependency in the same Python environment as **navigate**:

.. code-block:: console

    pip install "navigate-micro[zaber]"

For a source checkout, use ``pip install -e ".[zaber]"`` instead.

1. Connect the controller and use Zaber Launcher to identify its serial port,
   device address, and output numbers. Configure and reference the stages there.
2. Close the connection in Zaber Launcher before starting **navigate**.
3. Select :guilabel:`Zaber ASCII Controller` in the configurator. Set the port,
   controller address, software axes, and output mapping.
4. Set each linear axis's limits in **micrometres**. A 0--300 mm stage uses
   ``0.0`` and ``300000.0``. Keep the other microscope axes configured using
   their existing hardware or synthetic stages.

The following stage section configures an X-MCC2-T8N2 at address 2 on COM4
with two LDQ0300C-AE53T10A stages. Output 1 controls ``x`` and output 2 controls
``y``. The serial number is an optional identity check; replace it when using
a different controller. Merge this section into the appropriate microscope.

.. code-block:: yaml

    stage:
      hardware:
        - type: zaber.ZaberStage
          port: COM4
          baudrate: 115200
          timeout: 1.0
          device_number: 2
          serial_number: "157208"
          axes: [x, y]
          axes_mapping: [1, 2]
          motion_timeout: 60.0
      x_min: 0.0
      x_max: 300000.0
      y_min: 0.0
      y_max: 300000.0
      x_offset: 0.0
      y_offset: 0.0
      flip_x: false
      flip_y: false

``device_number`` is the controller's ASCII address, not its serial number.
``axes_mapping`` contains one-based output numbers on that controller. Omit the
mapping to use outputs 1, 2, and so on in software-axis order. Rotary stages
must map to ``theta`` and use degrees.

Startup identifies devices without moving, homing, activating, or changing
speed, acceleration, or tuning. An unreferenced axis rejects movement; reference
it in Zaber Launcher before use. Existing controller travel limits remain in
effect even if **navigate** software limits are disabled. ``timeout`` bounds
individual responses, with a one-second minimum matching the vendor SDK's
default. Older configurations below one second use that minimum; larger values
are respected. ``motion_timeout`` bounds blocking moves and stops the
affected outputs if the deadline expires. Multi-axis moves start each output
before waiting, but do not provide hardware-synchronized trajectories.

.. _zaber_servo_profiles:

Servo profiles and power-up persistence
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For a direct-drive stage, the correct servo tuning depends on its mounted load.
For example, the bottom motor of a stacked pair carries both the upper stage and
its payload. Verify that load's tuning before moving or referencing the motors.

Zaber's LIVE tuning is used immediately but is lost on power-up. Numbered presets
1--9 are stored in the controller. A separate startup selection determines which
preset is copied into LIVE on power-up. Saving **navigate** configuration does
not save LIVE tuning into a controller preset. See the vendor's
`servo parameter-set documentation
<https://www.zaber.com/protocol-manual?protocol=ASCII#servo>`_.

Open :guilabel:`Advanced Stage Parameters` and select the microscope. The
:guilabel:`Servo Profiles` tab is available for connected stage adapters that
provide this capability. It uses the existing connection; close other serial
clients first. Virtual Devices mode does not open the physical controller.

1. Select an axis and numbered preset, then choose :guilabel:`Refresh`. Inspect
   the controller and peripheral identities, LIVE values, startup preset contents,
   selected preset contents, and acceleration readbacks. Unsupported axes and
   failed reads are reported explicitly.
2. Choose :guilabel:`Export backup…` to save a new JSON evidence file. Exporting
   does not configure hardware. Keep the backup with the instrument's records.
3. After validating LIVE tuning for the mounted load, choose
   :guilabel:`Save LIVE to startup…` for the selected axis if needed. This explicit
   action backs up the reviewed state to a new file, copies LIVE into the chosen
   numbered preset, verifies its contents, selects it for power-up, and verifies
   readbacks. It does not change LIVE or acceleration. The chosen preset's previous
   contents are overwritten; inspect them before confirming.
4. Once LIVE matches the startup preset on **every mapped axis**, choose
   :guilabel:`Approve current profile…`. Describe the load and mounting and select
   a new JSON file. Approval records the observed settings; it does not tune the
   stage or demonstrate physical performance. **navigate** saves the profile path
   and checksum in that hardware entry's ``servo_profile`` and
   ``servo_profile_sha256`` fields.
5. On subsequent connections, the profile is checked before ordinary moves and
   acquisition preparation. :guilabel:`Verified` means the complete readback
   matches the approved profile, including identities, firmware, LIVE tuning,
   startup selection/contents and acceleration. A missing or edited file also
   blocks motion. Stop remains available.

Profiles cover all axes mapped by one Zaber hardware entry. Another microscope
sharing the same connection cannot bypass an active owner's profile guard.
All axes in that entry must support servo presets to approve or select a profile;
put non-servo motors in separate hardware entries. Preset writes are refused if
another open wrapper has an approved profile for the same physical output. Use a
configuration with only the owning microscope for preset maintenance.
Changing an approved startup selection requires explicit approval of a new profile
before motion resumes. A non-numbered startup selection can be inspected and
backed up, and LIVE can be saved to a numbered preset before commissioning.
Configurations without a profile retain the existing behavior and are shown as
:guilabel:`Not commissioned` or :guilabel:`Unsaved live changes`. Choose
:guilabel:`Use approved profile…` to attach an existing profile to matching
hardware; this pins the file's checksum without applying hardware settings.
Move the profile together with its configuration when transferring a lab PC.

If LIVE differs from an approved profile, :guilabel:`Restore approved LIVE…`
can explicitly copy the approved stored preset back into LIVE after a backup.
This changes servo holding behavior immediately. The stored preset must still
match the approved values, and identities and acceleration must match. If the
preset itself has changed, use Zaber Launcher for recovery and reverify; this
interface does not reconstruct tuning by writing individual parameters from JSON.
Copying presets within the controller avoids decimal conversion during restore.

Preset actions require idle motors, a fresh reviewed readback, and no acquisition
or retained slab ownership. Failed or partially acknowledged writes invalidate
verification and block new motion. Refresh and inspect the backup before an
explicit corrective operation or selection of a fully matching approved profile.
There is no automatic retry, retuning, warning clearing, acceleration change, or
hardware write when closing the popup. The ordinary :guilabel:`Save` button saves
software configuration only. A new load or firmware requires renewed validation
and an explicitly approved profile.

Hardware referencing from Advanced Stage Parameters
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The stage tab's :guilabel:`Home` button moves to the configured home coordinates.
To reference an unhomed linear Zaber axis using its controller's homing procedure:

1. Stop acquisition and all stage motion. Open the advanced stage parameters
   popup and select the microscope and axis to reference.
2. Refresh the servo settings. Select an approved profile or explicitly approve
   the validated LIVE/startup tuning for the mounted load, as described above.
   Every axis in that hardware entry must show :guilabel:`Verified`.
3. Choose :guilabel:`Hardware home axis…`, confirm that the full physical travel
   envelope is clear, and choose a new JSON backup filename.
4. Watch the status and position readback. Only the selected axis is commanded
   to home. Speed is temporarily limited to the lower of its current maximum
   speed and 1 mm/s. Acceleration, servo tuning and startup presets are unchanged.
5. Wait for completion. **navigate** restores the original maximum speed and
   checks the controller settings, LIVE tuning, startup tuning and acceleration
   against the pre-home backup before allowing other motion or acquisition.

Homing runs in the background. Use :guilabel:`Stop hardware home` or the ordinary
stage Stop control to cancel it. Cancellation does not imply that the axis is
referenced. Other stage moves, preset writes and acquisitions remain blocked
until cleanup finishes; keep the popup open to monitor progress. An already
referenced axis is rejected without issuing another home.

If a stop, readback or speed restoration fails, ownership remains reserved.
Inspect the error and hardware connection, then choose
:guilabel:`Recover homing cleanup`. This retries stop and settings verification;
it never restarts homing, clears warnings or reapplies tuning. A settings mismatch
must be investigated against the backup before recovery can succeed. Shutdown
also requests cancellation and requires confirmed cleanup before releasing devices.

Hardware referencing uses the controller's physical limits, because coordinates
before referencing may not represent the actual location. The worker monitors
warnings, finite positions, other outputs and following error (aborts at 300 µm),
with a deadline derived from travel and the capped speed. These checks do not
establish collision clearance or certify homing accuracy for a particular load.

.. note::

   An out-of-range target and an unreferenced axis are separate refusals. For a
   300 mm stage, 300500 micrometres is outside the configured travel range even
   when homed. Keep software limits enabled; disabling them does not reference
   the stage. The pre-motion profile check deliberately reads hardware each time:
   a cache based only on **navigate** writes cannot detect external tuning changes
   or a controller restart. Stop latency during these reads still needs hardware
   measurement before adopting a cached verification policy.

Offline deployment
~~~~~~~~~~~~~~~~~~

The Motion Library needs its device database for identification and unit
conversion. Normally, the first connection retrieves device information over the
internet and caches it for subsequent connections. A new motor, firmware version,
or SDK version may require updated database information.

For a lab PC that must work offline from its first connection:

1. On an internet-connected computer, download the database linked in the
   `Zaber device database guide
   <https://software.zaber.com/motion-library/docs/guides/advanced/device_db/>`_.
2. Extract ``devices-public-v2.sqlite.lzma`` and copy the resulting
   ``devices-public-v2.sqlite`` file to the lab PC.
3. Set ``NAVIGATE_ZABER_DEVICE_DB`` to that file before starting **navigate**.
   For example, in PowerShell:

   .. code-block:: powershell

       $env:NAVIGATE_ZABER_DEVICE_DB = "C:\Zaber\devices-public-v2.sqlite"
       navigate

The variable selects the SDK's local-file database source. It applies to every
Zaber connection in that process; restart **navigate** after changing it. The
file must exist before a serial port is opened. Keep it compatible with the
installed SDK, firmware and devices. This does not bypass identity checks or
replace physical units with uncalibrated native counts.

Hardware qualification
~~~~~~~~~~~~~~~~~~~~~~

The repository includes an opt-in stress test for two linear stages with a clear
0--300 mm travel envelope. It tests full-range moves, steps from 10 micrometres
down to 1 nanometre, concurrent monitoring, stopping, and reconnection. Encoder
readback measures controller behavior; it does not establish absolute physical
positioning accuracy or prove that a commanded nanometre step is resolved.

Run only after checking the travel envelope and closing other serial clients.
For the example hardware, these PowerShell commands run a ten-minute test at
100 mm/s and save the measurements as JSON:

.. code-block:: powershell

    $env:PYTHONPATH = "src"
    $env:NAVIGATE_ZABER_PORT = "COM4"
    $env:NAVIGATE_ZABER_ADDRESS = "2"
    $env:NAVIGATE_ZABER_SERIAL = "157208"
    $env:NAVIGATE_ZABER_DURATION = "600"
    $env:NAVIGATE_ZABER_MAX_SPEED = "100"
    pytest -p no:cov -o addopts= -m hardware test/model/devices/stages/test_zaber_hardware.py

The test never writes acceleration or servo tuning. It restores the original
speed settings and positions, and checks that acceleration is unchanged.
``NAVIGATE_ZABER_MAX_SPEED`` optionally extends the speed sweep through 250, 500,
1000, and 1500 mm/s; select a value appropriate for the installed stages and
load. ``NAVIGATE_ZABER_REPORT`` selects the JSON output path (default:
``.cache/zaber-stress.json``). Ordinary tests do not access hardware.

Continuous-slab motion
~~~~~~~~~~~~~~~~~~~~~~

The :ref:`Zaber slab motion adapter <zaber_slab_motion>` uses the Continuous Slab
interfaces from PR #1278. It supports finite forward/reverse sweeps, bounded
positioning, encoder-based settling checks and retained ownership during recovery.
The current two-axis stack uses an explicit fixed height. A future height motor
can be supplied by a separate vendor through a composite adapter.

This is motion support, not qualified image acquisition. Camera/DAQ arming is
blocked until finite position pulses, pulse division and scan-window gating are
implemented and checked with the PXI system. Raw encoder quadrature must not be
treated as one frame trigger per requested image spacing.

---------------

Synthetic Stage
---------------
If no stage is present for a particular axis, one must configure the software to use a synthetic
stage. For example, not all microscopes have a theta axis.


.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
            stage:
              hardware:
                -
                  type: synthetic
                  serial_number: 001
                  axes: [x, y, z, theta, f]
                  axes_mapping: [A, B, C, D, E]
                  volts_per_micron: 0.0
                  min: 0.0
                  max: 1.0
                  controllername:
                  stages:
                  refmode:
                  port:
                  baudrate: 0
              joystick_axes: [x, y, z]
              x_min: -10000.0
              x_max: 10000.0
              y_min: -10000.0
              y_max: 10000.0
              z_min: -10000.0
              z_max: 10000.0
              theta_min: 0.0
              theta_max: 360.0
              f_min: -10000.0
              f_max: 10000.0
              x_offset: 0.0
              y_offset: 0.0
              z_offset: 0.0
              theta_offset: 0.0
              f_offset: 0.0
              flip_x: False
              flip_y: False
              flip_z: False
              flip_f: False

|
