"""Hard address-space/commit cap for the one-request calculation process."""

import os

MEMORY_BYTES = 512 * 1024 * 1024


def limit_memory(cap=MEMORY_BYTES):
    if os.name == "nt":
        import win32api
        import win32job

        job = win32job.CreateJobObject(None, "")
        info_type = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, info_type)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info["ProcessMemoryLimit"] = cap
        win32job.SetInformationJobObject(job, info_type, info)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        return job

    import resource

    inherited = resource.getrlimit(resource.RLIMIT_AS)
    cap = min([cap, *(limit for limit in inherited if limit != resource.RLIM_INFINITY)])
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
