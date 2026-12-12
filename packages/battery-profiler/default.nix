{
  lib,
  python3,
  runCommand,
}:
runCommand "battery-profiler"
  {
    meta = {
      description = "Adaptive battery profiling daemon and calibrated percentage estimator";
      license = lib.licenses.mit;
      mainProgram = "battery-profiler";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    {
      printf '#!%s/bin/python3\n' "${python3}"
      tail -n +2 ${./battery_profiler.py}
    } > "$out/bin/battery-profiler"
    chmod 0755 "$out/bin/battery-profiler"
  ''
