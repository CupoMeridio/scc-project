-- FILE: scripts/test_predict.lua
-- PURPOSE: Lua script interpreted by the multithreaded 'wrk' benchmark to generate HTTP POST requests.

-- wrk.method: sets the global HTTP verb used for all generated requests (POST).
wrk.method = "POST"

-- wrk.headers: Lua table holding the HTTP headers included in each request.
-- "Content-Type": "application/json" tells the FastAPI server that the payload is JSON.
wrk.headers["Content-Type"] = "application/json"

-- math.randomseed(os.time()): initialises Lua's pseudo-random number generator
-- with the current seconds of the system clock (Epoch time), so that each run does not
-- generate the very same sequence of values.
math.randomseed(os.time())

-- request(): special predefined wrk function.
-- wrk calls it before sending each HTTP request, to customise its content.
request = function()
    -- math.random(10000, 59999): random integer in a pool of 50,000 patients
    -- (PATIENT_10000 .. PATIENT_59999), simulating the 50,000 customers expected by the assignment.
    local patient_id = "PATIENT_" .. math.random(10000, 59999)
    
    -- Simulates a random glucose value between 4.5 and 10.5 mmol/L.
    local current_glucose = 4.5 + (math.random(0, 60) * 0.1)
    
    -- Simulates an insulin level (0 to 8 U) and a Hovorka CHO absorption rate (0.0 to 6.0).
    local recent_insulin = math.random(0, 8) * 1.0
    local recent_carbs = math.random(0, 60) * 0.1

    -- Builds the payload following the OhioT1DM schema (13 glucose samples in mmol/L + 14 exogenous).
    local payload = string.format([[{
  "patient_id": "%s",
  "glucose_history": [4.2, 4.0, 3.8, 3.6, 3.5, 3.7, 3.9, 4.3, 5.0, 5.5, 6.1, 6.7, %.1f],
  "exogenous_inputs": [%.1f, %.1f, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
}]], patient_id, current_glucose, recent_insulin, recent_carbs)

    return wrk.format("POST", "/predict", nil, payload)
end

-- response(): callback run by wrk when each HTTP response arrives.
-- It inspects the status code and immediately reports on stderr any code other than 200 OK
-- (e.g. 308 redirect, 429 rate limit or 503 unavailability), preventing false positives in the SLA reports.
response = function(status, headers, body)
    if status ~= 200 then
        io.stderr:write(string.format("[WRK WARNING] Received HTTP code %d (expected 200 OK)\n", status))
    end
end
