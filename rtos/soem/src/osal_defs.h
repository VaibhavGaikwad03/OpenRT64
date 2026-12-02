/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_SOEM_OSAL_DEFS_H
#define OPENRT64_SOEM_OSAL_DEFS_H

#include <time.h>

#define OSAL_PACKED_BEGIN
#define OSAL_PACKED __attribute__((__packed__))
#define OSAL_PACKED_END
#define EC_PRINT(...) ((void)0)

typedef struct timespec ec_timet;
typedef struct k_mutex osal_mutext;

#endif
