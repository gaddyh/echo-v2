"""Shared edit-validation fixtures (PR #6 / echo-v2 parity).

The SINGLE source of truth for edit replacement-content cases that
the lab agent's validator (`edit_sink.is_good_payload`) and Echo's
parser (`echo_v2.services.waha_messages.parse_envelope_fields`)
must classify IDENTICALLY. Each case is (name, content, good):

- ``good=True``  - Echo extracts text (outcome applied, possibly the
  verified-empty ""): the agent treats it as a successful decryption.
- ``good=False`` - Echo classifies it edit_unresolved, edit_malformed
  or edit_unsupported: the agent must never treat it as a successful
  decryption (an ACK of it never blocks a later valid upgrade).

The semantics mirror Echo's ``_edit_content`` decision tree EXACTLY,
including its short-circuit rules (the FIRST applicable field
decides; an invalid conversation alongside a valid media caption is
malformed; an image without a caption decides unresolved even when a
later video carries one).

Both repositories run THESE fixtures against their ACTUAL
implementations:
- echo-v2 (this repository): tests/services/test_waha_messages.py
  parses each case through the ACTUAL parser (parse_envelope_fields)
  and (when the lab repo is available via LAB_REPO or a sibling
  ../upcloud-waha-lab) cross-checks the lab agent's is_good_payload.
- upcloud-waha-lab: exp/test_agent.py asserts is_good_payload for
  each case and (when an echo-v2 checkout is available via
  ECHO_V2_REPO or a sibling ../echo-v2) runs the same wire payload
  through Echo's actual parser and asserts agreement.

Keep the two lists synchronized (copy this file verbatim).
"""

# (name, replacement content, expected good)
SHARED_EDIT_CONTENT_FIXTURES = [
    # conversation
    ("conversation-string", {"conversation": "edited text"}, True),
    ("conversation-empty", {"conversation": ""}, True),
    ("conversation-null", {"conversation": None}, False),
    (
        "conversation-invalid-with-caption",
        {"conversation": 5, "imageMessage": {"caption": "cap"}},
        False,
    ),
    # extendedTextMessage
    ("extended-text", {"extendedTextMessage": {"text": "hello"}}, True),
    ("extended-text-empty", {"extendedTextMessage": {"text": ""}}, True),
    ("extended-text-null", {"extendedTextMessage": {"text": None}}, False),
    ("extended-not-a-dict", {"extendedTextMessage": "nope"}, False),
    (
        "extended-absent-text-falls-through",
        {"extendedTextMessage": {}, "documentMessage": {"caption": "d"}},
        True,
    ),
    # richResponseMessage
    (
        "rich-submessages",
        {
            "richResponseMessage": {
                "submessages": [{"messageType": "T", "messageText": "a"}]
            }
        },
        True,
    ),
    (
        "rich-submessages-empty-text",
        {
            "richResponseMessage": {
                "submessages": [{"messageType": "T", "messageText": ""}]
            }
        },
        True,
    ),
    (
        "rich-submessages-null-text",
        {
            "richResponseMessage": {
                "submessages": [{"messageType": "T", "messageText": None}]
            }
        },
        False,
    ),
    (
        "rich-submessages-empty-list",
        {"richResponseMessage": {"submessages": []}},
        False,
    ),
    ("rich-not-a-dict", {"richResponseMessage": "nope"}, False),
    # media (Echo's fixed order: image, video, document - the FIRST
    # present key decides; an absent caption stops the search)
    ("image-caption", {"imageMessage": {"caption": "cap"}}, True),
    ("image-caption-empty", {"imageMessage": {"caption": ""}}, True),
    ("image-caption-null", {"imageMessage": {"caption": None}}, False),
    (
        "image-no-caption-video-caption",
        {"imageMessage": {}, "videoMessage": {"caption": "v"}},
        False,
    ),
    ("image-not-a-dict", {"imageMessage": "nope"}, False),
    ("video-caption", {"videoMessage": {"caption": "v"}}, True),
    ("document-caption", {"documentMessage": {"caption": "d"}}, True),
    # no applicable content
    ("empty-object", {}, False),
    ("bare-context-info", {"messageContextInfo": {}}, False),
    ("unknown-future-format", {"unknownFutureMessage": {"x": 1}}, False),
]


def shared_fixture_payload(content):
    """Build a wire payload (the plain protocolMessage edit form)
    carrying one fixture's replacement content.

    Uses the lowercase ``key.id`` form (parsed identically by Echo
    before and after the GOWS-casing fix) so the fixtures run against
    any parser revision."""
    import json

    return json.dumps(
        {
            "Info": {
                "ID": "FX",
                "Chat": "955@lid",
                "IsFromMe": False,
                "Edit": "1",
                "Timestamp": "2026-12-26 18:43:06+00:00",
            },
            "Message": {
                "protocolMessage": {
                    "type": "MESSAGE_EDIT",
                    "key": {"id": "ORIG1", "fromMe": True, "remoteJid": "955@lid"},
                    "editedMessage": content,
                    "timestampMS": "1798310586000",
                }
            },
            "IsReal": False,
        },
        ensure_ascii=False,
    )
