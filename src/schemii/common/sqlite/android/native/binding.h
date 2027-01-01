#ifndef SCHEMII_OWNER_VFS_H
#define SCHEMII_OWNER_VFS_H

#include "arena.h"

/* Called by the signed bridge, serialized with acquisition and drain. */
SCRATCH_API int schemii_vfs_register_v1(int locked_home_fd, scratch_registrar driver_register);
SCRATCH_API int schemii_vfs_stop_v1(void);

/* Private to the built-in module. Only one scope per worker thread. */
int owner_begin(scratch_op *token);
int owner_bind(int directory, int database);
int owner_status(void);
int owner_prepare_close(void);
int owner_finish(void);
void owner_fence(void);

#endif
