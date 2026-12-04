/* Keep the existing four-second, 16 kHz alarm tone followed by one second
 * of silence, with a single supervised output process and no network. */
#define MIPOD_WAV_RATE 16000
#define MIPOD_LOOP_SILENCE_SAMPLES 16000
#define MIPOD_CHILD_DEATH_SIGNAL SIGKILL
#include "../ambient/loop-player.c"
