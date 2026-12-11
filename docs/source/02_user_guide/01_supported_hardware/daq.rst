.. |br| raw:: html

   <br>

.. _hardware_daq:

======================
Data Acquisition Cards
======================

Data acquisition cards deliver and receive analog and digital signals. To acquire an image, the software calculates all of the analog and digital waveforms and queues these waveforms on the data acquisition card. Upon receipt of a trigger (either from the software itself, or an external piece of hardware), all of the analog and digital signals are delivered in parallel. This provides deterministic behavior on a per-frame basis, which is necessary for proper acquisition of light-sheet data. It does not however provide us with deterministic behavior between image frames, and some jitter in timing is anticipated.


------------------

.. _daq-ni-vs-asi:

National Instruments vs. ASI
-----------------------------

The following comparison considers not only the hardware differences between the two devices,
but also the software implementation within **navigate**.

.. list-table::
   :header-rows: 1

   * - **NI DAQ**
     - **ASI Tiger Controller**
   * - Requires independent wiring.
     - BNC outputs on Tiger Controller.
   * - More analog/digital channels
     - Fewer analog/digital channels
   * - 100 kHz sampling rate
     - 4 kHz evaluation rate
   * - Arbitrary analog/digital waveforms
     - Limited to predefined waveforms
       (Ramp, Triangle, Square, Sine, DC)
   * - Software-driven triggers
     - Hardware-driven triggers
   * - For each image, turns on laser, |br|
       triggers analog waveforms |br|
       (camera + galvo + remote focus), |br|
       then turns off laser.
     - Sets up all waveforms at the beginning of the acquisition, |br|
       then triggers each waveform deterministically through hardware.
   * - Latency between software trigger |br|
       and waveform output.
     - Negligible latency between hardware trigger and waveform output
   * - Software takes over between |br|
       each image. Jitter possible.
     - Hardware handles timing between each image. Negligible jitter. |br|
       Software only takes over between stacks or when stop is pressed.

Information on setting up one particular ASI setup can be found in the
`Altair getting started guide <https://thedeanlab.github.io/altair/getting_started/getting_started.html>`_.
This is the recommended setup for `Altair <https://thedeanlab.github.io/altair/index.html>`_, a microscope designed by the Dean Lab for dissemination purposes. A diagram and discussion on how the logic is implemented in **navigate** can be found :ref:`here <asi_logic>`.

.. toctree::
   :maxdepth: 1

   asi_logic


------------------

.. _hardware_ni:

National Instruments
--------------------
In principle, most NI-based data acquisition cards should work with the software, so long
as there are a sufficient number of analog and digital ports, and the sampling rate (typically 100 kHz)
is high enough per port.

Prior to installing the card within
the computer, first install the `NI-DAQmx drivers <https://www.ni.com/en/support/downloads/drivers/download.ni-daq-mx.html>`_.
Once installed, connect the PCIe or PXIe-based device to the computer. A functioning
system should be recognized by the operating system, and visible in the Windows Device
Manager as a **NI Data Acquisition Device**.

.. note::

    **navigate** has been tested with the following versions of the NI-DAQmx drivers:

    - 22.5.0
    - 22.8.0
    - 23.3.0
    - 23.8.0


.. tip::

    **The most important aspect is to wire up the breakout box properly.**

    To find the device pin outs for your NI-based data acquisition card, open NI
    MAX, find the card under devices, right-click and select "device pinouts".

    Important: Should you use the SCB-68A breakout box, do not look at the pinout on
    the back of the cover. This is misleading. You must look at the device pinouts in
    NI MAX.


.. note::

    For NI-based cards, ``port0/line1`` is the equivalent of ``P0.1``.
    There are multiple pins for each PFIO, including source, out, gate, etc. You must
    use the out terminal.


- Identify the device name in NI MAX, and change it if you would like. Common names are
  ``Dev1``, ``Dev2``, etc. This name must correspond with the pinouts provided in the
  configuration file.

- Connect the ``master_trigger_out_line`` to the ``trigger_source`` with a direct wire,
  commonly ``PXI6259/port0/line1`` and ``/PXI6259/PFI0``. In this example, the default name
  for the device (e.g., ``Dev1``) has been changed to ``PXI6259``.

- Connect the ``camera_trigger_out_line`` to the camera's ``Ext. Trigger`` input.
  For a counter channel such as ``Dev1/ctr0``, use its counter-output terminal.
  A single hardware-timed digital line such as ``Dev1/port0/line0`` is also
  supported; use that line's terminal instead.

- DAQ self-reset is disabled by default. Leave ``trigger_reset_count`` unset,
  or set it to ``0``, unless the system has DAQ instability during long
  acquisitions. For affected systems, set a positive trigger count and adjust
  the value for the microscope computer.

- These values must precisely match those in the configuration file. An example is provided below:


.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
          daq:
              hardware:
                type: NI
              sample_rate: 10000
              trigger_reset_count: 0
              master_trigger_out_line: PXI6259/port0/line1
              camera_trigger_out_line: /PXI6259/ctr0
              trigger_source: /PXI6259/PFIO
              laser_port_switcher: PXI6733/port0/line0
              laser_switch_state: False

Sharing a digital camera trigger with Continuous Slab
"""""""""""""""""""""""""""""""""""""""""""""""""""""

On a PXIe-6738, normal live/conventional acquisition and Continuous Slab can
share ``port0/line0``. Configure the camera for external, positive-edge triggering
and stop the current acquisition before switching modes. Normal acquisition
uses the DO timing engine; slab retains its encoder-driven waveform. No extra
AO channel or counter is reserved for the normal digital camera trigger.

For the SCB-68A on **PXIe-6738 Connector 0**, this example keeps the camera on
terminal **2**, with digital ground on **36**. Install a separate jumper from
terminal **6** (P1.3) to **40** (PFI4) for the normal master-trigger loopback:

.. code-block:: yaml

   daq:
     hardware:
       type: NI
       name: daq
     sample_rate: 100000
     camera_trigger_out_line: PXI1Slot4/port0/line0
     master_trigger_out_line: PXI1Slot4/port1/line3
     trigger_source: /PXI1Slot4/PFI4
     laser_port_switcher: ""
     trigger_reset_count: 0

Substitute your actual device name. Leave the slab encoder on PFI0, terminal
**4**, and retain the slab program's camera line on ``port0/line0``. Never jumper
a driven master output onto the encoder input or tie two camera outputs together.
These terminal numbers apply to the supported cable arrangements in the
`NI SCB-68A 6738 pinout guide, pages 7 and 9
<https://download.ni.com/support/manuals/371806a.pdf>`_.

Digital camera pulses are 4 ms wide, delayed by ``camera_delay`` from each
sweep's start. The sweep must fit that delay, the pulse, and a final low sample.
Zero delay uses one initial low sample. Waveform repeat and expand settings
produce one pulse per sweep. The finite waveform ends low, and Stop or a failed
acquisition explicitly drives the line low before releasing it. A failed clear
or low write prevents handoff to slab acquisition. Other NI models require a
hardware-timed digital line and an onboard DO sample clock; static-only PFI
lines cannot substitute for this camera output.

This selects triggering hardware; it does not set camera exposure or guarantee
an achieved frame rate. Camera readout, waveform timing, and host processing
still affect live acquisition speed. It also does not configure laser gating.

|

------------------


**navigate** has been tested with the following NI-based cards:

PCIe/PXIe-6738
"""""""""""""""

The PCIe-6738 can only create one software-timed analog task for every four channels.
As such, the lasers much be attached to analog output ports outside of the banks (shown as solid lines in the device pinout) used
by the galvo/remote focus units. For example, if you use ao0, ao2, and ao6 for the
remote focus, galvo, and galvo stage, the lasers should be connected to ao8, ao9, and
ao10. In such a configuration, they will not compete with the other analog output
ports. Since only one task will be created created on the ao8, ao9, ao10 bank at a time
(only one laser is on at a time), only one laser can be on at a time. If we wanted to
turn lasers on simultaneously, we could distribute the lasers across independent banks
(e.g. ao8, ao14, ao19).

.. collapse:: Device Pinout

    .. image:: ../../images/6738_pinout.png

|

------------------


PCIe/PXIe-6259
"""""""""""""""

The PXI-6259 can create one software-timed analog task per channel. As such, the
galvo/remote focus/lasers can be attached to any of the analog output ports. The 6259 has
two connectors, and it is important to make sure that the analog and digital ports that you
are using are connected to the correct connector. For example, if you are using ``ao0``, this is
located on ``connector 0``.

.. collapse:: Device Pinout

    .. image:: ../../images/6259_pinout.png

|

------------------


PCIe/PXIe-6723
"""""""""""""""

The PXI-6723 can also create one software-timed analog task per channel. As such, the analog
outputs can be wired up as is most convenient.

.. collapse:: Device Pinout

    .. image:: ../../images/6723_pinout.png

------------------

Applied Scientific Instrumentation
----------------------------------

Tiger Controller
""""""""""""""""

.. warning::

    USE OF THE TIGER CONTROLLER AS A DATA ACQUISITION CARD IS STILL IN DEVELOPMENT.


The ASI `Tiger Controller <https://www.asiimaging.com/controllers/tiger-controller/>`_ is
a multi-purpose controller for ASI stages, filter wheels, and dichroic sliders.
It can also control lasers, shutters, remote focusing devices, and galvanometers. More
information for these devices can be found on their respective documentation pages.

Remote focus device, galvanometer, and analog laser control is done by the `TGGALVO <https://asiimaging.com/docs/tggalvo>`_ control card. 
Shutter and digital laser control is done by the `TGPLC <https://asiimaging.com/docs/tiger_programmable_logic_card>`_ control card.
TGPLC output 1 delivers the camera trigger signal (equivalent to camera_trigger_out_line for the NI Card).

We communicate with Tiger Controllers via a serial port. It is recommended that you
first establish communication with the device using `ASI provided software <https://asiimaging.com/docs/products/tiger>`_.
If not, simply install the `USB driver <https://www.asiimaging.com/support/downloads/usb-support-on-ms-2000-wk-controllers/>`_ 
to communicate with the Tiger Controller

.. note::

    **navigate** has been tested with the following versions of the ASI's Tiger
    Controller software:

    - Tiger Controller 2.2.0.

.. note::
    Some users have reported intermittent connection issues at random intervals when
    used with Coherent OBIS lasers. These issues, and how to address them, are discussed
    in the :ref:`communication challenges <obis_tiger_connection>` section.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
          daq:
            hardware:
              type: ASI
              port: COM4

|

------------------

Synthetic Data Acquisition Card
-------------------------------
If no data acquisition card is present, one must configure the software to use a synthetic
data acquisition card.

.. collapse:: Configuration File

    .. code-block:: yaml

      microscopes:
        microscope_name:
          daq:
              hardware:
                type: NI
              sample_rate: 10000
              master_trigger_out_line: PXI6259/port0/line1
              camera_trigger_out_line: /PXI6259/ctr0
              trigger_source: /PXI6259/PFIO
              laser_port_switcher: PXI6733/port0/line0
              laser_switch_state: False

|
