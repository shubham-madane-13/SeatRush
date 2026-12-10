"""Lua scripts. Redis runs each script as ONE indivisible step, which is how we
get multi-key atomicity (the 'concurrency control' heart of the project)."""

# KEYS[1]=userhold:<user>  KEYS[2..n]=seat:<show>:<id>
# ARGV: user, ttl, hold value ("show|A1,A2,...")
# ALL-OR-NOTHING: either every seat is claimed for this user or none is, so two
# people fighting over overlapping groups can never each end up with half.
# SET NX / EXISTS inside one script = exactly one claimant per seat.
HOLD = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 'ALREADY_HOLDING' end
for i = 2, #KEYS do
  if redis.call('EXISTS', KEYS[i]) == 1 then return 'TAKEN' end
end
for i = 2, #KEYS do
  redis.call('SET', KEYS[i], ARGV[1], 'EX', ARGV[2])
end
redis.call('SET', KEYS[1], ARGV[3], 'EX', ARGV[2])
return 'OK'
"""

# Compare-and-delete: only the owner may release, so a late/expired client can
# never delete somebody else's hold. Returns how many seat keys it released.
# KEYS as above; ARGV: user, hold value
RELEASE = """
local n = 0
for i = 2, #KEYS do
  if redis.call('GET', KEYS[i]) == ARGV[1] then redis.call('DEL', KEYS[i]); n = n + 1 end
end
if redis.call('GET', KEYS[1]) == ARGV[2] then redis.call('DEL', KEYS[1]) end
return n
"""

# KEYS[1]=queue:waiting (zset, score=ticket) KEYS[2]=queue:seq KEYS[3]=admitted:<user>
# ARGV: user.  Idempotent: re-joining keeps your original place.
JOIN = """
if redis.call('EXISTS', KEYS[3]) == 1 then return -1 end
local ticket = redis.call('ZSCORE', KEYS[1], ARGV[1])
if ticket then return tonumber(ticket) end
ticket = redis.call('INCR', KEYS[2])
redis.call('ZADD', KEYS[1], ticket, ARGV[1])
return ticket
"""

# KEYS[1]=queue:waiting KEYS[2]=queue:batch   ARGV: n, ttl, admitted_prefix
# Pops the n oldest waiters and marks them admitted, atomically, so a crash
# can never lose users between "removed from queue" and "marked admitted".
ADMIT = """
local popped = redis.call('ZPOPMIN', KEYS[1], ARGV[1])
if #popped == 0 then return 0 end
local batch = redis.call('INCR', KEYS[2])
for i = 1, #popped, 2 do
  redis.call('SET', ARGV[3] .. popped[i], batch, 'EX', ARGV[2])
end
return #popped / 2
"""
