/* A process that does nothing. The twin starts copies of it under other names
 * so that ps, kill and /proc show the processes the simulated machine runs. */
#include <unistd.h>
int main(void) { for (;;) pause(); }
