# RI-01 and RI-35 with library checks of datacontract-cli

All three sessions of part E wrote these two rules as SQL, because the library checks of
datacontract-cli 1.3.1 skip NULLs. These two contract parts, written by hand after the sessions, show that a second library
check for missing values keeps both rules at level E0. The verdicts on their worked
examples are right (`out/`: one file per example and one for the clean base batch). They are not part of any count
in the tables.
