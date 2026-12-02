/* SPDX-License-Identifier: MIT */
#ifndef OPENRT64_SOEM_OSHW_H
#define OPENRT64_SOEM_OSHW_H

#include <soem/soem.h>

uint16 oshw_htons(uint16 hostshort);
ec_adaptert *oshw_find_adapters(void);
void oshw_free_adapters(ec_adaptert *adapter);

#endif
