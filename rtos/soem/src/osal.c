/* SPDX-License-Identifier: MIT */
#include <zephyr/kernel.h>
#include <osal.h>

/* ecx_init() reserves one mutex for the lab's single SOEM context. */
K_MEM_SLAB_DEFINE_STATIC(mailbox_mutexes, sizeof(struct k_mutex), 1,
			  __alignof__(struct k_mutex));

void *osal_mutex_create(void)
{
	void *storage;
	if (k_mem_slab_alloc(&mailbox_mutexes, &storage, K_NO_WAIT) != 0) {
		return NULL;
	}
	k_mutex_init(storage);
	return storage;
}

void osal_mutex_destroy(void *mutex)
{
	if (mutex != NULL) {
		k_mem_slab_free(&mailbox_mutexes, mutex);
	}
}

void osal_mutex_lock(void *mutex)
{
	k_mutex_lock(mutex, K_FOREVER);
}

void osal_mutex_unlock(void *mutex)
{
	k_mutex_unlock(mutex);
}
