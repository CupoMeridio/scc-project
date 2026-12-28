-- FILE: scripts/test_meals.lua
-- PURPOSE: Lua script of wrk for the complete path of the stress test (run_stress_test.sh fullpath).
--
-- Every request is a real meal declaration (POST /api/patient/meals, 0 g like the SLA monitor, so
-- the declared carbohydrates do not add up) with the session cookie of one of the stress test
-- patients, in turn: the per-user limits stay active and the load is spread over all of them.
--
-- Arguments after `--`: <cookie file> <threads> <requests per second> [<first cookie>]
--   cookie file: one `name=value` session cookie per line (stress_tools.py login);
--   threads:     the -t of wrk: thread k uses the cookies k, k+threads, k+2*threads, ...;
--   requests/s:  total target rate. Each thread sends its requests on a fixed schedule (one every
--                threads/rate seconds, wall clock), so the rate does not grow when the latency drops
--                and every patient is reached at regular intervals, below the per-user limit. When
--                the cluster is slower than the schedule, every connection is busy and the rate
--                measured is what the cluster takes;
--   first cookie: requests already sent by the runs before this one (warm-up steps), so that this run
--                continues the rotation where they stopped. Starting from any other point, some
--                patients would get the meals of two runs in the same minute of the per-user limit.
--                Without it the first cookie depends on the wall clock, which continues the rotation
--                only between runs at the same rate.
--
-- At the end it prints how many responses were refused by a rate limit (429), had another
-- error, or had no forecast because the patient's readings were missing or too old.

local ffi = require("ffi")
ffi.cdef[[
    typedef struct { long tv_sec; long tv_usec; } timeval;
    int gettimeofday(timeval *tv, void *tz);
]]
local tv = ffi.new("timeval")

local function now_ms()
    ffi.C.gettimeofday(tv, nil)
    return tonumber(tv.tv_sec) * 1000 + tonumber(tv.tv_usec) / 1000
end

local threads = {}
local next_id = 0

function setup(thread)
    thread:set("tid", next_id)
    next_id = next_id + 1
    table.insert(threads, thread)
end

function init(args)
    local path = args[1]
    local nthreads = tonumber(args[2]) or 1
    local rate = tonumber(args[3]) or 0
    interval_ms = rate > 0 and (1000 * nthreads / rate) or 0
    -- The threads start a fraction of the interval apart, so their requests interleave.
    next_slot = now_ms() + interval_ms * tid / nthreads
    cookies = {}
    local i = 0
    for raw in io.lines(path) do
        local line = raw:gsub("\r$", "")
        if line ~= "" then
            if i % nthreads == tid then
                table.insert(cookies, line)
            end
            i = i + 1
        end
    end
    -- One patient in twenty stays out of the rotation, for the repeated calls (see request).
    spare = math.floor(#cookies / 20)
    rotation = #cookies - spare
    spare_position = 0
    -- First cookie: after those of the previous runs, or one every interval_ms since the epoch.
    local first = tonumber(args[4])
    if first then
        position = math.floor(first / nthreads) % rotation
    else
        position = interval_ms > 0 and math.floor(next_slot / interval_ms) % rotation or 0
    end
    start_ms = next_slot
    advanced = 0
    limited = 0
    failed = 0
    no_data = 0
    forecasts = 0
end

function request()
    -- wrk calls request() again when a TLS write has to be repeated (connections closed by a reload of
    -- the gateway), up to hundreds of times for one request. The rotation therefore never gets ahead of
    -- the schedule: the calls in excess use the spare patients instead of skipping to later ones, who
    -- would get their next meal too early for the per-user limit.
    local due = math.huge
    if interval_ms > 0 then
        due = math.floor((now_ms() - start_ms) / interval_ms + 0.5) + 1
    end
    local cookie
    if advanced < due or spare == 0 then
        advanced = advanced + 1
        position = position % rotation + 1
        cookie = cookies[position]
    else
        spare_position = spare_position % spare + 1
        cookie = cookies[rotation + spare_position]
    end
    return wrk.format("POST", "/api/patient/meals",
        { ["Content-Type"] = "application/json", ["Cookie"] = cookie },
        '{"carbs_g":0.0}')
end

function delay()
    if interval_ms == 0 then
        return 0
    end
    local slot = next_slot
    next_slot = next_slot + interval_ms
    local wait = slot - now_ms()
    if wait < 0 then
        -- Behind the schedule: the slot is used at once, and the schedule does not try to recover
        -- the lost requests with a burst.
        if wait < -interval_ms then
            next_slot = now_ms() + interval_ms
        end
        return 0
    end
    return math.floor(wait)
end

function response(status, headers, body)
    if status == 429 then
        limited = limited + 1
    elseif status ~= 200 then
        failed = failed + 1
    elseif string.find(body, "NO_RECENT_DATA", 1, true) then
        no_data = no_data + 1
    else
        forecasts = forecasts + 1
    end
end

function done(summary, latency, requests)
    local totals = { limited = 0, failed = 0, no_data = 0, forecasts = 0 }
    for _, thread in ipairs(threads) do
        totals.limited = totals.limited + thread:get("limited")
        totals.failed = totals.failed + thread:get("failed")
        totals.no_data = totals.no_data + thread:get("no_data")
        totals.forecasts = totals.forecasts + thread:get("forecasts")
    end
    io.write(string.format("MEALS forecasts=%d no_recent_data=%d rate_limited=%d other_errors=%d\n",
        totals.forecasts, totals.no_data, totals.limited, totals.failed))
    io.write(string.format("LATENCY_MS mean=%.1f p50=%.1f p95=%.1f p99=%.1f\n",
        latency.mean / 1000, latency:percentile(50) / 1000, latency:percentile(95) / 1000,
        latency:percentile(99) / 1000))
end
