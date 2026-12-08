# The live-event puller: pulls a Kaltura entry into the relay's feed path, and switches the
# event channel between that feed and its standby. See event.py for the whole of what it
# does and why.
#
# Runs all the time and does nothing until armed, for the same reason the slate does: a
# component started on demand has never been tested at the moment it is needed.
#
# Built on the host from this context, like the watchdog and the slate. No registry.
FROM alpine:3.22@sha256:5291449c3df73caf6ed85e649dec1b9e818b39a5d8c871e97afc13e9cd5e8fa8

# ffmpeg copies (-c copy); it never encodes, so the relay's two vCPUs are not touched.
RUN apk add --no-cache ffmpeg python3

COPY event.py /usr/local/bin/event.py
RUN chmod 0755 /usr/local/bin/event.py

# Unprivileged. It reads the control file and the feed's playlist, and writes three small
# files in its own state directory, which nginx reads. The uid must match relay-apply.sh,
# which creates that directory; a test pins the two together.
RUN adduser -D -u 10003 event
USER event

ENTRYPOINT ["python3", "-u", "/usr/local/bin/event.py"]
