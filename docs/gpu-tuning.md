# GPU tuning

Boreas can write NVIDIA clock offsets, clock limits and a power limit for each mode.
It is off by default. Turn on **Apply GPU tuning** in the GPU tuning card on the Fans and power page.

## What it changes

| Setting | Range | NVML call |
|---|---|---|
| Core clock offset | ±250 MHz, inside the driver's range | `nvmlDeviceSetClockOffsets` (older drivers: `nvmlDeviceSetGpcClkVfOffset`) |
| Memory clock offset | ±500 MHz, inside the driver's range | `nvmlDeviceSetClockOffsets` (older drivers: `nvmlDeviceSetMemClkVfOffset`) |
| Core clock limit | the driver's supported clocks; lowest position = Off | `nvmlDeviceSetGpuLockedClocks` / `nvmlDeviceResetGpuLockedClocks` |
| Memory clock limit | the driver's supported clocks; lowest position = Off | `nvmlDeviceSetMemoryLockedClocks` / `nvmlDeviceResetMemoryLockedClocks` |
| GPU power limit | the driver's min..max; only where the driver allows it | `nvmlDeviceSetPowerManagementLimit` |

Large offsets crash the GPU, so the caps are much narrower than what the driver accepts.
On many laptops the driver does not allow a power limit (`nvidia-smi` shows `[N/A]`).
nvidia-powerd and the firmware set the ceiling there, and the card shows it instead of a slider.

## When it is written

- Only while the dGPU is awake. Boreas never wakes the dGPU for this.
- Again every time the dGPU wakes up, and when you switch modes or press Apply.
- Turning **Apply GPU tuning** off puts the driver's values back once. The power limit goes back to the
  value the driver had before Boreas changed it.
- In Ultimate (the display runs on the dGPU) it is written only when you press Apply, never on its own.

## Safety

- Every NVML call runs in a short-lived helper process (`boreas/nvml.py`). If the driver hangs, the helper
  is killed after 8 s. After two timeouts in a row Boreas stops asking for a minute.
- If the driver reports that the GPU needs a reset, GPU tuning is turned off for that mode.
- If a write fails halfway, Boreas remembers the values that may already be in the driver and puts them
  back when GPU tuning is turned off.
- Crash guard: after a write Boreas keeps a marker file for 10 minutes. If the system goes down in that
  time, the next start does not apply the tuning on its own and shows a notice until you dismiss it.
  Check the values on the GPU tuning card (move a slider or the switch) and press Apply to use it again.
  An Apply that only changes the fans or the power limits does not count.

## Live status

The GPU status card shows clocks, power draw, temperature, load, video memory, performance state,
throttle reason and the PCIe link every 2 s while the page is open.
It reads nothing while the dGPU is asleep, and nothing on battery in hybrid mode, so the dGPU can sleep.

## Command line

```
boreasctl gpu-tune                      # the active mode's values and the driver's ranges
boreasctl gpu-tune on|off|reset
boreasctl gpu-tune core-offset -100     # MHz; 0 removes it
boreasctl gpu-tune mem-offset 200
boreasctl gpu-tune core-lock 1800|off
boreasctl gpu-tune mem-lock 6001|off
boreasctl gpu-tune power-limit 90|default
```
