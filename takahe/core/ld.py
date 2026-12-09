import copy
import datetime
import logging
import os
import re
import urllib.parse as urllib_parse
from collections.abc import Container
from typing import Any

from dateutil import parser
from pyld import jsonld

from core.exceptions import ActivityPubFormatError
from core.neodb_context import EVENT_TERMS, JOURNAL_TERMS, LOCATION_TERMS, POST_TERMS

logger = logging.getLogger(__name__)

schemas = {
    "unknown": {
        "contentType": "application/ld+json",
        "documentUrl": "unknown",
        "contextUrl": None,
        "document": {
            "@context": {},
        },
    },
    "www.w3.org/ns/activitystreams": {
        "contentType": "application/ld+json",
        "documentUrl": "http://www.w3.org/ns/activitystreams",
        "contextUrl": None,
        "document": {
            "@context": {
                "@vocab": "_:",
                "xsd": "http://www.w3.org/2001/XMLSchema#",
                "as": "https://www.w3.org/ns/activitystreams#",
                "ldp": "http://www.w3.org/ns/ldp#",
                "vcard": "http://www.w3.org/2006/vcard/ns#",
                "id": "@id",
                "type": "@type",
                "Accept": "as:Accept",
                "Activity": "as:Activity",
                "IntransitiveActivity": "as:IntransitiveActivity",
                "Add": "as:Add",
                "Announce": "as:Announce",
                "Application": "as:Application",
                "Arrive": "as:Arrive",
                "Article": "as:Article",
                "Audio": "as:Audio",
                "Block": "as:Block",
                "Collection": "as:Collection",
                "CollectionPage": "as:CollectionPage",
                "Relationship": "as:Relationship",
                "Create": "as:Create",
                "Delete": "as:Delete",
                "Dislike": "as:Dislike",
                "Document": "as:Document",
                "Event": "as:Event",
                "Follow": "as:Follow",
                "Flag": "as:Flag",
                "Group": "as:Group",
                "Ignore": "as:Ignore",
                "Image": "as:Image",
                "Invite": "as:Invite",
                "Join": "as:Join",
                "Leave": "as:Leave",
                "Like": "as:Like",
                "Link": "as:Link",
                "Mention": "as:Mention",
                "Note": "as:Note",
                "Object": "as:Object",
                "Offer": "as:Offer",
                "OrderedCollection": "as:OrderedCollection",
                "OrderedCollectionPage": "as:OrderedCollectionPage",
                "Organization": "as:Organization",
                "Page": "as:Page",
                "Person": "as:Person",
                "Place": "as:Place",
                "Profile": "as:Profile",
                "Question": "as:Question",
                "Reject": "as:Reject",
                "Remove": "as:Remove",
                "Service": "as:Service",
                "TentativeAccept": "as:TentativeAccept",
                "TentativeReject": "as:TentativeReject",
                "Tombstone": "as:Tombstone",
                "Undo": "as:Undo",
                "Update": "as:Update",
                "Video": "as:Video",
                "View": "as:View",
                "Listen": "as:Listen",
                "Read": "as:Read",
                "Move": "as:Move",
                "Travel": "as:Travel",
                "IsFollowing": "as:IsFollowing",
                "IsFollowedBy": "as:IsFollowedBy",
                "IsContact": "as:IsContact",
                "IsMember": "as:IsMember",
                "subject": {"@id": "as:subject", "@type": "@id"},
                "relationship": {"@id": "as:relationship", "@type": "@id"},
                "actor": {"@id": "as:actor", "@type": "@id"},
                "attributedTo": {"@id": "as:attributedTo", "@type": "@id"},
                "attachment": {"@id": "as:attachment", "@type": "@id"},
                "bcc": {"@id": "as:bcc", "@type": "@id"},
                "bto": {"@id": "as:bto", "@type": "@id"},
                "cc": {"@id": "as:cc", "@type": "@id"},
                "context": {"@id": "as:context", "@type": "@id"},
                "current": {"@id": "as:current", "@type": "@id"},
                "first": {"@id": "as:first", "@type": "@id"},
                "generator": {"@id": "as:generator", "@type": "@id"},
                "icon": {"@id": "as:icon", "@type": "@id"},
                "image": {"@id": "as:image", "@type": "@id"},
                "inReplyTo": {"@id": "as:inReplyTo", "@type": "@id"},
                "items": {"@id": "as:items", "@type": "@id"},
                "instrument": {"@id": "as:instrument", "@type": "@id"},
                "orderedItems": {
                    "@id": "as:items",
                    "@type": "@id",
                    "@container": "@list",
                },
                "last": {"@id": "as:last", "@type": "@id"},
                "location": {"@id": "as:location", "@type": "@id"},
                "next": {"@id": "as:next", "@type": "@id"},
                "object": {"@id": "as:object", "@type": "@id"},
                "oneOf": {"@id": "as:oneOf", "@type": "@id"},
                "anyOf": {"@id": "as:anyOf", "@type": "@id"},
                "closed": {"@id": "as:closed", "@type": "xsd:dateTime"},
                "origin": {"@id": "as:origin", "@type": "@id"},
                "accuracy": {"@id": "as:accuracy", "@type": "xsd:float"},
                "prev": {"@id": "as:prev", "@type": "@id"},
                "preview": {"@id": "as:preview", "@type": "@id"},
                "replies": {"@id": "as:replies", "@type": "@id"},
                "result": {"@id": "as:result", "@type": "@id"},
                "audience": {"@id": "as:audience", "@type": "@id"},
                "partOf": {"@id": "as:partOf", "@type": "@id"},
                "tag": {"@id": "as:tag", "@type": "@id"},
                "target": {"@id": "as:target", "@type": "@id"},
                "to": {"@id": "as:to", "@type": "@id"},
                "url": {"@id": "as:url", "@type": "@id"},
                "altitude": {"@id": "as:altitude", "@type": "xsd:float"},
                "content": "as:content",
                "contentMap": {"@id": "as:content", "@container": "@language"},
                "name": "as:name",
                "nameMap": {"@id": "as:name", "@container": "@language"},
                "duration": {"@id": "as:duration", "@type": "xsd:duration"},
                "endTime": {"@id": "as:endTime", "@type": "xsd:dateTime"},
                "height": {"@id": "as:height", "@type": "xsd:nonNegativeInteger"},
                "href": {"@id": "as:href", "@type": "@id"},
                "hreflang": "as:hreflang",
                "latitude": {"@id": "as:latitude", "@type": "xsd:float"},
                "longitude": {"@id": "as:longitude", "@type": "xsd:float"},
                "mediaType": "as:mediaType",
                "published": {"@id": "as:published", "@type": "xsd:dateTime"},
                "radius": {"@id": "as:radius", "@type": "xsd:float"},
                "rel": "as:rel",
                "startIndex": {
                    "@id": "as:startIndex",
                    "@type": "xsd:nonNegativeInteger",
                },
                "startTime": {"@id": "as:startTime", "@type": "xsd:dateTime"},
                "summary": "as:summary",
                "summaryMap": {"@id": "as:summary", "@container": "@language"},
                "totalItems": {
                    "@id": "as:totalItems",
                    "@type": "xsd:nonNegativeInteger",
                },
                "units": "as:units",
                "updated": {"@id": "as:updated", "@type": "xsd:dateTime"},
                "width": {"@id": "as:width", "@type": "xsd:nonNegativeInteger"},
                "describes": {"@id": "as:describes", "@type": "@id"},
                "formerType": {"@id": "as:formerType", "@type": "@id"},
                "deleted": {"@id": "as:deleted", "@type": "xsd:dateTime"},
                "inbox": {"@id": "ldp:inbox", "@type": "@id"},
                "outbox": {"@id": "as:outbox", "@type": "@id"},
                "following": {"@id": "as:following", "@type": "@id"},
                "followers": {"@id": "as:followers", "@type": "@id"},
                "streams": {"@id": "as:streams", "@type": "@id"},
                "preferredUsername": "as:preferredUsername",
                "endpoints": {"@id": "as:endpoints", "@type": "@id"},
                "uploadMedia": {"@id": "as:uploadMedia", "@type": "@id"},
                "proxyUrl": {"@id": "as:proxyUrl", "@type": "@id"},
                "liked": {"@id": "as:liked", "@type": "@id"},
                "oauthAuthorizationEndpoint": {
                    "@id": "as:oauthAuthorizationEndpoint",
                    "@type": "@id",
                },
                "oauthTokenEndpoint": {"@id": "as:oauthTokenEndpoint", "@type": "@id"},
                "provideClientKey": {"@id": "as:provideClientKey", "@type": "@id"},
                "signClientKey": {"@id": "as:signClientKey", "@type": "@id"},
                "sharedInbox": {"@id": "as:sharedInbox", "@type": "@id"},
                "Public": {"@id": "as:Public", "@type": "@id"},
                "source": "as:source",
                "likes": {"@id": "as:likes", "@type": "@id"},
                "shares": {"@id": "as:shares", "@type": "@id"},
                "alsoKnownAs": {"@id": "as:alsoKnownAs", "@type": "@id"},
            }
        },
    },
    "w3id.org/security/v1": {
        "contentType": "application/ld+json",
        "documentUrl": "http://w3id.org/security/v1",
        "contextUrl": None,
        "document": {
            "@context": {
                "id": "@id",
                "type": "@type",
                "dc": "http://purl.org/dc/terms/",
                "sec": "https://w3id.org/security#",
                "xsd": "http://www.w3.org/2001/XMLSchema#",
                "EcdsaKoblitzSignature2016": "sec:EcdsaKoblitzSignature2016",
                "Ed25519Signature2018": "sec:Ed25519Signature2018",
                "EncryptedMessage": "sec:EncryptedMessage",
                "GraphSignature2012": "sec:GraphSignature2012",
                "LinkedDataSignature2015": "sec:LinkedDataSignature2015",
                "LinkedDataSignature2016": "sec:LinkedDataSignature2016",
                "CryptographicKey": "sec:Key",
                "authenticationTag": "sec:authenticationTag",
                "canonicalizationAlgorithm": "sec:canonicalizationAlgorithm",
                "cipherAlgorithm": "sec:cipherAlgorithm",
                "cipherData": "sec:cipherData",
                "cipherKey": "sec:cipherKey",
                "created": {"@id": "dc:created", "@type": "xsd:dateTime"},
                "creator": {"@id": "dc:creator", "@type": "@id"},
                "digestAlgorithm": "sec:digestAlgorithm",
                "digestValue": "sec:digestValue",
                "domain": "sec:domain",
                "encryptionKey": "sec:encryptionKey",
                "expiration": {"@id": "sec:expiration", "@type": "xsd:dateTime"},
                "expires": {"@id": "sec:expiration", "@type": "xsd:dateTime"},
                "initializationVector": "sec:initializationVector",
                "iterationCount": "sec:iterationCount",
                "nonce": "sec:nonce",
                "normalizationAlgorithm": "sec:normalizationAlgorithm",
                "owner": {"@id": "sec:owner", "@type": "@id"},
                "password": "sec:password",
                "privateKey": {"@id": "sec:privateKey", "@type": "@id"},
                "privateKeyPem": "sec:privateKeyPem",
                "publicKey": {"@id": "sec:publicKey", "@type": "@id"},
                "publicKeyBase58": "sec:publicKeyBase58",
                "publicKeyPem": "sec:publicKeyPem",
                "publicKeyWif": "sec:publicKeyWif",
                "publicKeyService": {"@id": "sec:publicKeyService", "@type": "@id"},
                "revoked": {"@id": "sec:revoked", "@type": "xsd:dateTime"},
                "salt": "sec:salt",
                "signature": "sec:signature",
                "signatureAlgorithm": "sec:signingAlgorithm",
                "signatureValue": "sec:signatureValue",
            }
        },
    },
    "w3id.org/identity/v1": {
        "contentType": "application/ld+json",
        "documentUrl": "http://w3id.org/identity/v1",
        "contextUrl": None,
        "document": {
            "@context": {
                "id": "@id",
                "type": "@type",
                "cred": "https://w3id.org/credentials#",
                "dc": "http://purl.org/dc/terms/",
                "identity": "https://w3id.org/identity#",
                "perm": "https://w3id.org/permissions#",
                "ps": "https://w3id.org/payswarm#",
                "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
                "sec": "https://w3id.org/security#",
                "schema": "http://schema.org/",
                "xsd": "http://www.w3.org/2001/XMLSchema#",
                "Group": "https://www.w3.org/ns/activitystreams#Group",
                "claim": {"@id": "cred:claim", "@type": "@id"},
                "credential": {"@id": "cred:credential", "@type": "@id"},
                "issued": {"@id": "cred:issued", "@type": "xsd:dateTime"},
                "issuer": {"@id": "cred:issuer", "@type": "@id"},
                "recipient": {"@id": "cred:recipient", "@type": "@id"},
                "Credential": "cred:Credential",
                "CryptographicKeyCredential": "cred:CryptographicKeyCredential",
                "about": {"@id": "schema:about", "@type": "@id"},
                "address": {"@id": "schema:address", "@type": "@id"},
                "addressCountry": "schema:addressCountry",
                "addressLocality": "schema:addressLocality",
                "addressRegion": "schema:addressRegion",
                "comment": "rdfs:comment",
                "created": {"@id": "dc:created", "@type": "xsd:dateTime"},
                "creator": {"@id": "dc:creator", "@type": "@id"},
                "description": "schema:description",
                "email": "schema:email",
                "familyName": "schema:familyName",
                "givenName": "schema:givenName",
                "image": {"@id": "schema:image", "@type": "@id"},
                "label": "rdfs:label",
                "name": "schema:name",
                "postalCode": "schema:postalCode",
                "streetAddress": "schema:streetAddress",
                "title": "dc:title",
                "url": {"@id": "schema:url", "@type": "@id"},
                "Person": "schema:Person",
                "PostalAddress": "schema:PostalAddress",
                "Organization": "schema:Organization",
                "identityService": {"@id": "identity:identityService", "@type": "@id"},
                "idp": {"@id": "identity:idp", "@type": "@id"},
                "Identity": "identity:Identity",
                "paymentProcessor": "ps:processor",
                "preferences": {"@id": "ps:preferences", "@type": "@vocab"},
                "cipherAlgorithm": "sec:cipherAlgorithm",
                "cipherData": "sec:cipherData",
                "cipherKey": "sec:cipherKey",
                "digestAlgorithm": "sec:digestAlgorithm",
                "digestValue": "sec:digestValue",
                "domain": "sec:domain",
                "expires": {"@id": "sec:expiration", "@type": "xsd:dateTime"},
                "initializationVector": "sec:initializationVector",
                "member": {"@id": "schema:member", "@type": "@id"},
                "memberOf": {"@id": "schema:memberOf", "@type": "@id"},
                "nonce": "sec:nonce",
                "normalizationAlgorithm": "sec:normalizationAlgorithm",
                "owner": {"@id": "sec:owner", "@type": "@id"},
                "password": "sec:password",
                "privateKey": {"@id": "sec:privateKey", "@type": "@id"},
                "privateKeyPem": "sec:privateKeyPem",
                "publicKey": {"@id": "sec:publicKey", "@type": "@id"},
                "publicKeyPem": "sec:publicKeyPem",
                "publicKeyService": {"@id": "sec:publicKeyService", "@type": "@id"},
                "revoked": {"@id": "sec:revoked", "@type": "xsd:dateTime"},
                "signature": "sec:signature",
                "signatureAlgorithm": "sec:signatureAlgorithm",
                "signatureValue": "sec:signatureValue",
                "CryptographicKey": "sec:Key",
                "EncryptedMessage": "sec:EncryptedMessage",
                "GraphSignature2012": "sec:GraphSignature2012",
                "LinkedDataSignature2015": "sec:LinkedDataSignature2015",
                "accessControl": {"@id": "perm:accessControl", "@type": "@id"},
                "writePermission": {"@id": "perm:writePermission", "@type": "@id"},
            }
        },
    },
    "www.w3.org/ns/did/v1": {
        "contentType": "application/ld+json",
        "documentUrl": "www.w3.org/ns/did/v1",
        "contextUrl": None,
        "document": {
            "@context": {
                "@protected": True,
                "id": "@id",
                "type": "@type",
                "alsoKnownAs": {
                    "@id": "https://www.w3.org/ns/activitystreams#alsoKnownAs",
                    "@type": "@id",
                },
                "assertionMethod": {
                    "@id": "https://w3id.org/security#assertionMethod",
                    "@type": "@id",
                    "@container": "@set",
                },
                "authentication": {
                    "@id": "https://w3id.org/security#authenticationMethod",
                    "@type": "@id",
                    "@container": "@set",
                },
                "capabilityDelegation": {
                    "@id": "https://w3id.org/security#capabilityDelegationMethod",
                    "@type": "@id",
                    "@container": "@set",
                },
                "capabilityInvocation": {
                    "@id": "https://w3id.org/security#capabilityInvocationMethod",
                    "@type": "@id",
                    "@container": "@set",
                },
                "controller": {
                    "@id": "https://w3id.org/security#controller",
                    "@type": "@id",
                },
                "keyAgreement": {
                    "@id": "https://w3id.org/security#keyAgreementMethod",
                    "@type": "@id",
                    "@container": "@set",
                },
                "service": {
                    "@id": "https://www.w3.org/ns/did#service",
                    "@type": "@id",
                    "@context": {
                        "@protected": True,
                        "id": "@id",
                        "type": "@type",
                        "serviceEndpoint": {
                            "@id": "https://www.w3.org/ns/did#serviceEndpoint",
                            "@type": "@id",
                        },
                    },
                },
                "verificationMethod": {
                    "@id": "https://w3id.org/security#verificationMethod",
                    "@type": "@id",
                },
            }
        },
    },
    "w3id.org/security/data-integrity/v1": {
        "contentType": "application/ld+json",
        "documentUrl": "https://w3id.org/security/data-integrity/v1",
        "contextUrl": None,
        "document": {
            "@context": {
                "id": "@id",
                "type": "@type",
                "@protected": True,
                "proof": {
                    "@id": "https://w3id.org/security#proof",
                    "@type": "@id",
                    "@container": "@graph",
                },
                "DataIntegrityProof": {
                    "@id": "https://w3id.org/security#DataIntegrityProof",
                    "@context": {
                        "@protected": True,
                        "id": "@id",
                        "type": "@type",
                        "challenge": "https://w3id.org/security#challenge",
                        "created": {
                            "@id": "http://purl.org/dc/terms/created",
                            "@type": "http://www.w3.org/2001/XMLSchema#dateTime",
                        },
                        "domain": "https://w3id.org/security#domain",
                        "expires": {
                            "@id": "https://w3id.org/security#expiration",
                            "@type": "http://www.w3.org/2001/XMLSchema#dateTime",
                        },
                        "nonce": "https://w3id.org/security#nonce",
                        "proofPurpose": {
                            "@id": "https://w3id.org/security#proofPurpose",
                            "@type": "@vocab",
                            "@context": {
                                "@protected": True,
                                "id": "@id",
                                "type": "@type",
                                "assertionMethod": {
                                    "@id": "https://w3id.org/security#assertionMethod",
                                    "@type": "@id",
                                    "@container": "@set",
                                },
                                "authentication": {
                                    "@id": "https://w3id.org/security#authenticationMethod",
                                    "@type": "@id",
                                    "@container": "@set",
                                },
                                "capabilityInvocation": {
                                    "@id": "https://w3id.org/security#capabilityInvocationMethod",
                                    "@type": "@id",
                                    "@container": "@set",
                                },
                                "capabilityDelegation": {
                                    "@id": "https://w3id.org/security#capabilityDelegationMethod",
                                    "@type": "@id",
                                    "@container": "@set",
                                },
                                "keyAgreement": {
                                    "@id": "https://w3id.org/security#keyAgreementMethod",
                                    "@type": "@id",
                                    "@container": "@set",
                                },
                            },
                        },
                        "cryptosuite": "https://w3id.org/security#cryptosuite",
                        "proofValue": {
                            "@id": "https://w3id.org/security#proofValue",
                            "@type": "https://w3id.org/security#multibase",
                        },
                        "verificationMethod": {
                            "@id": "https://w3id.org/security#verificationMethod",
                            "@type": "@id",
                        },
                    },
                },
            }
        },
    },
    "w3id.org/security/multikey/v1": {
        "contentType": "application/ld+json",
        "documentUrl": "https://w3id.org/security/multikey/v1",
        "contextUrl": None,
        "document": {
            "@context": {
                "id": "@id",
                "type": "@type",
                "@protected": True,
                "Multikey": {
                    "@id": "https://w3id.org/security#Multikey",
                    "@context": {
                        "@protected": True,
                        "id": "@id",
                        "type": "@type",
                        "controller": {
                            "@id": "https://w3id.org/security#controller",
                            "@type": "@id",
                        },
                        "revoked": {
                            "@id": "https://w3id.org/security#revoked",
                            "@type": "http://www.w3.org/2001/XMLSchema#dateTime",
                        },
                        "expires": {
                            "@id": "https://w3id.org/security#expiration",
                            "@type": "http://www.w3.org/2001/XMLSchema#dateTime",
                        },
                        "publicKeyMultibase": {
                            "@id": "https://w3id.org/security#publicKeyMultibase",
                            "@type": "https://w3id.org/security#multibase",
                        },
                        "secretKeyMultibase": {
                            "@id": "https://w3id.org/security#secretKeyMultibase",
                            "@type": "https://w3id.org/security#multibase",
                        },
                    },
                },
            },
        },
    },
    "*/schemas/litepub-0.1.jsonld": {
        "contentType": "application/ld+json",
        "documentUrl": "http://w3id.org/security/v1",
        "contextUrl": None,
        "document": {
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
                {
                    "Emoji": "toot:Emoji",
                    "Hashtag": "as:Hashtag",
                    "PropertyValue": "schema:PropertyValue",
                    "atomUri": "ostatus:atomUri",
                    "conversation": {"@id": "ostatus:conversation", "@type": "@id"},
                    "discoverable": "toot:discoverable",
                    "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
                    "capabilities": "litepub:capabilities",
                    "ostatus": "http://ostatus.org#",
                    "schema": "http://schema.org#",
                    "toot": "http://joinmastodon.org/ns#",
                    "misskey": "https://misskey-hub.net/ns#",
                    "fedibird": "http://fedibird.com/ns#",
                    "value": "schema:value",
                    "sensitive": "as:sensitive",
                    "litepub": "http://litepub.social/ns#",
                    "invisible": "litepub:invisible",
                    "directMessage": "litepub:directMessage",
                    "listMessage": {"@id": "litepub:listMessage", "@type": "@id"},
                    "quote": {
                        "@id": "https://w3id.org/fep/044f#quote",
                        "@type": "@id",
                    },
                    "quoteUrl": "as:quoteUrl",
                    "quoteUri": "fedibird:quoteUri",
                    "_misskey_quote": "misskey:_misskey_quote",
                    "quoteAuthorization": {
                        "@id": "https://w3id.org/fep/044f#quoteAuthorization",
                        "@type": "@id",
                    },
                    "QuoteAuthorization": "https://w3id.org/fep/044f#QuoteAuthorization",
                    "QuoteRequest": "https://w3id.org/fep/044f#QuoteRequest",
                    "gts": "https://gotosocial.org/ns#",
                    "interactionPolicy": {
                        "@id": "gts:interactionPolicy",
                        "@type": "@id",
                    },
                    "canQuote": {"@id": "gts:canQuote", "@type": "@id"},
                    "automaticApproval": {
                        "@id": "gts:automaticApproval",
                        "@type": "@id",
                    },
                    "manualApproval": {
                        "@id": "gts:manualApproval",
                        "@type": "@id",
                    },
                    "interactingObject": {
                        "@id": "gts:interactingObject",
                        "@type": "@id",
                    },
                    "interactionTarget": {
                        "@id": "gts:interactionTarget",
                        "@type": "@id",
                    },
                    "oauthRegistrationEndpoint": {
                        "@id": "litepub:oauthRegistrationEndpoint",
                        "@type": "@id",
                    },
                    "EmojiReact": "litepub:EmojiReact",
                    "ChatMessage": "litepub:ChatMessage",
                    "alsoKnownAs": {"@id": "as:alsoKnownAs", "@type": "@id"},
                    "vcard": "http://www.w3.org/2006/vcard/ns#",
                    "formerRepresentations": "litepub:formerRepresentations",
                },
            ]
        },
    },
    "joinmastodon.org/ns": {
        "contentType": "application/ld+json",
        "documentUrl": "http://joinmastodon.org/ns",
        "contextUrl": None,
        "document": {
            "@context": {
                "toot": "http://joinmastodon.org/ns#",
                "discoverable": "toot:discoverable",
                "indexable": "toot:indexable",
                "devices": "toot:devices",
                "featured": "toot:featured",
                "featuredTags": "toot:featuredTags",
            },
        },
    },
    "funkwhale.audio/ns": {
        "contentType": "application/ld+json",
        "documentUrl": "http://funkwhale.audio/ns",
        "contextUrl": None,
        "document": {
            "@context": {
                "id": "@id",
                "type": "@type",
                "as": "https://www.w3.org/ns/activitystreams#",
                "schema": "http://schema.org#",
                "fw": "https://funkwhale.audio/ns#",
                "xsd": "http://www.w3.org/2001/XMLSchema#",
                "Album": "fw:Album",
                "Track": "fw:Track",
                "Artist": "fw:Artist",
                "Library": "fw:Library",
                "bitrate": {"@id": "fw:bitrate", "@type": "xsd:nonNegativeInteger"},
                "size": {"@id": "fw:size", "@type": "xsd:nonNegativeInteger"},
                "position": {"@id": "fw:position", "@type": "xsd:nonNegativeInteger"},
                "disc": {"@id": "fw:disc", "@type": "xsd:nonNegativeInteger"},
                "library": {"@id": "fw:library", "@type": "@id"},
                "track": {"@id": "fw:track", "@type": "@id"},
                "cover": {"@id": "fw:cover", "@type": "as:Link"},
                "album": {"@id": "fw:album", "@type": "@id"},
                "artists": {"@id": "fw:artists", "@type": "@id", "@container": "@list"},
                "released": {"@id": "fw:released", "@type": "xsd:date"},
                "musicbrainzId": "fw:musicbrainzId",
                "license": {"@id": "fw:license", "@type": "@id"},
                "copyright": "fw:copyright",
                "category": "sc:category",
                "language": "sc:inLanguage",
            }
        },
    },
    "schema.org": {
        "contentType": "application/ld+json",
        "documentUrl": "https://schema.org/docs/jsonldcontext.json",
        "contextUrl": None,
        "document": {
            "@context": {
                "schema": "http://schema.org/",
                "PropertyValue": {"@id": "schema:PropertyValue"},
                "value": {"@id": "schema:value"},
            },
        },
    },
    "purl.org/wytchspace/ns/ap/1.0": {
        "contentType": "application/ld+json",
        "documentUrl": "https://purl.org/wytchspace/ns/ap/1.0",
        "contextUrl": None,
        "document": {
            "@context": {
                "wytch": "https://ns.wytch.space/ap/1.0.jsonld",
            },
        },
    },
}

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.Z"
DATETIME_TZ_FORMAT = "%Y-%m-%dT%H:%M:%S+00:00"
DATETIME_MS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def builtin_document_loader(url: str, options={}):
    # Get URL without scheme
    pieces = urllib_parse.urlparse(url)
    if pieces.hostname is None:
        logger.info(f"No host name for json-ld schema: {url!r}")
        return schemas["unknown"]
    key = pieces.hostname + pieces.path.rstrip("/")
    try:
        return schemas[key]
    except KeyError:
        try:
            key = "*" + pieces.path.rstrip("/")
            return schemas[key]
        except KeyError:
            # return an empty context instead of throwing an error
            logger.info(f"Ignoring unknown json-ld schema: {url!r}")
            return schemas["unknown"]


DEFAULT_EXTENSION_TERMS = {
    "blurhash": "toot:blurhash",
    "Emoji": "toot:Emoji",
    "focalPoint": {"@container": "@list", "@id": "toot:focalPoint"},
    "Hashtag": "as:Hashtag",
    "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
    "sensitive": "as:sensitive",
    "toot": "http://joinmastodon.org/ns#",
    "votersCount": "toot:votersCount",
    "featured": {"@id": "toot:featured", "@type": "@id"},
    # FEP-8a8e: the collection of the events to come of an actor
    "upcomingEvents": {
        "@id": "https://w3id.org/fep/8a8e/upcomingEvents",
        "@type": "@id",
    },
    "ostatus": "http://ostatus.org#",
    "conversation": {"@id": "ostatus:conversation", "@type": "@id"},
    "litepub": "http://litepub.social/ns#",
    "directMessage": "litepub:directMessage",
    # As in Mastodon's CONTEXT_EXTENSION_MAP. Mastodon compacts LD-signed
    # activities with its own context, so a key it defines and we do not
    # comes back as a blank-node key. quoteUrl stays undefined: Mastodon has
    # no term for it, so its catch-all gives the bare key back.
    "featuredTags": {"@id": "toot:featuredTags", "@type": "@id"},
    "attributionDomains": {"@id": "toot:attributionDomains", "@container": "@set"},
    "quote": {"@id": "https://w3id.org/fep/044f#quote", "@type": "@id"},
    "quoteUri": "http://fedibird.com/ns#quoteUri",
    "_misskey_quote": "https://misskey-hub.net/ns#_misskey_quote",
    "gts": "https://gotosocial.org/ns#",
    "interactionPolicy": {"@id": "gts:interactionPolicy", "@type": "@id"},
    "canFeature": {"@id": "https://w3id.org/fep/7aa9#canFeature", "@type": "@id"},
    "canQuote": {"@id": "gts:canQuote", "@type": "@id"},
    "automaticApproval": {"@id": "gts:automaticApproval", "@type": "@id"},
    "QuoteAuthorization": "https://w3id.org/fep/044f#QuoteAuthorization",
    "FeatureAuthorization": "https://w3id.org/fep/7aa9#FeatureAuthorization",
    "interactingObject": {"@id": "gts:interactingObject", "@type": "@id"},
    "interactionTarget": {"@id": "gts:interactionTarget", "@type": "@id"},
}

# An LD signature covers the expanded graph only: not the sender's term
# definitions, and not terms it leaves undefined, which the catch-all
# vocabulary turns into blank-node properties that RDF conversion drops.
# A document vouched for only by such a signature is read with these terms,
# with the catch-all reset, so neither can change what we read.
TRUSTED_INBOUND_CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    schemas["*/schemas/litepub-0.1.jsonld"]["document"]["@context"][2],
    {
        **DEFAULT_EXTENSION_TERMS,
        # On inbound relays read NeoDB terms inside journal pieces only;
        # the "value" on a profile field still belongs to schema.org.
        **POST_TERMS,
        "relatedWith": {**POST_TERMS["relatedWith"], "@context": JOURNAL_TERMS},
        # event terms within an Event, and address terms within its location
        "Event": {"@id": "as:Event", "@context": EVENT_TERMS},
        "location": {"@id": "as:location", "@type": "@id", "@context": LOCATION_TERMS},
        # sent both as a tag: URI string and as an IRI
        "conversation": "ostatus:conversation",
        "@vocab": None,
    },
]


def _has_neodb_pieces(value) -> bool:
    # A post can be the response itself, an activity's object, or one of
    # several embedded posts in an outbox or featured collection.
    if isinstance(value, dict):
        return "relatedWith" in value or any(map(_has_neodb_pieces, value.values()))
    if isinstance(value, list):
        return any(map(_has_neodb_pieces, value))
    return False


def _has_events(value: Any) -> bool:
    if isinstance(value, dict):
        return value.get("type") == "Event" or any(map(_has_events, value.values()))
    if isinstance(value, list):
        return any(map(_has_events, value))
    return False


# compaction turns a list of one into its value; Gancio drops an Event whose
# to, cc, tag or attachment is not a list
_EVENT_LIST_FIELDS = ("to", "cc", "tag", "attachment")


def _list_event_fields(value: Any) -> None:
    if isinstance(value, dict):
        if value.get("type") == "Event":
            for key in _EVENT_LIST_FIELDS:
                if key in value and not isinstance(value[key], list):
                    value[key] = [value[key]]
        for v in value.values():
            _list_event_fields(v)
    elif isinstance(value, list):
        for v in value:
            _list_event_fields(v)


def canonicalise(
    json_data: dict,
    include_security: bool = False,
    outbound: bool = True,
    trusted: bool = False,
) -> dict:
    """
    Given an ActivityPub JSON-LD document, round-trips it through the LD
    systems to end up in a canonicalised, compacted format.

    If no context is provided, supplies one automatically. With trusted, the
    document is compacted with TRUSTED_INBOUND_CONTEXT instead of its own.

    For most well-structured incoming data this won't actually do anything,
    but it's probably good to abide by the spec.
    """
    if not isinstance(json_data, dict):
        raise ValueError("Pass decoded JSON data into LDDocument")

    context = json_data.get("@context", [])

    if not isinstance(context, list):
        context = [context]

    if not context:
        context.append("https://www.w3.org/ns/activitystreams")
        context.append(dict(DEFAULT_EXTENSION_TERMS))
        if outbound and _has_neodb_pieces(json_data):
            # Property-scoped contexts are JSON-LD 1.1 only. An AS2
            # consumer in 1.0 mode must be able to read the whole post.
            context.append({**JOURNAL_TERMS, **POST_TERMS})
        if outbound and _has_events(json_data):
            # flat, as for the pieces: also an event tags an item
            context.append({**POST_TERMS, **EVENT_TERMS, **LOCATION_TERMS})

    if include_security:
        context.append("https://w3id.org/security/v1")

    json_data["@context"] = context

    has_events = outbound and _has_events(json_data)
    j = jsonld.compact(
        jsonld.expand(json_data),
        copy.deepcopy(TRUSTED_INBOUND_CONTEXT) if trusted else context,
    )
    if not outbound:
        return j
    if has_events:
        _list_event_fields(j)

    # patch outbound json to make it compatible with various implementations
    def _patch(v):
        return (
            [
                x
                if x != "as:Public"
                else "https://www.w3.org/ns/activitystreams#Public"
                for x in v
            ]
            if isinstance(v, list)
            else v
            if v != "as:Public"
            else ["https://www.w3.org/ns/activitystreams#Public"]
        )

    for k in ["to", "cc"]:
        v = j.get(k)
        if v:
            j[k] = _patch(v)
    if isinstance(j.get("object"), dict):
        for k in ["to", "cc"]:
            v = j["object"].get(k)
            if v:
                j["object"][k] = _patch(v)
    return j


def get_list(container, key) -> list:
    """
    Given a JSON-LD value (that can be either a list, or a dict if it's just
    one item), always returns a list"""
    if key not in container:
        return []
    value = container[key]
    if not isinstance(value, list):
        return [value]
    return value


def get_str_or_id(value: str | dict | None, key: str = "id") -> str | None:
    """
    Given a value that could be a str or {"id": str}, return the str.
    Callers feed the result to URI lookups, so a nested value that is not
    itself a string is no more usable than a missing one.
    """
    if isinstance(value, str):
        return value
    elif isinstance(value, dict):
        nested = value.get(key)
        return nested if isinstance(nested, str) else None
    return None


# The generic ActivityStreams base classes, which JSON-LD permits alongside
# a concrete type (e.g. ["Activity", "Create"])
GENERIC_AS_TYPES = frozenset(
    {
        "activity",
        "collection",
        "collectionpage",
        "document",
        "intransitiveactivity",
        "link",
        "object",
        "orderedcollection",
        "orderedcollectionpage",
    }
)


def get_first_concrete_type(
    value, preferred: Container[str] | None = None
) -> str | None:
    """
    Given an AS ``type`` value (a string or, per JSON-LD, a list of
    strings), return the first concrete type lowercased, preferring
    anything over the generic ActivityStreams base classes.

    ``preferred`` is an optional set of known types to pick first
    regardless of order, so a vocabulary-prefixed duplicate does not win
    (e.g. ["foaf:Person", "Person"] -> "person").
    """
    if not isinstance(value, list):
        value = [value]
    types = [item.lower() for item in value if isinstance(item, str) and item]
    if not types:
        return None
    if preferred is not None:
        known = next((item for item in types if item in preferred), None)
        if known:
            return known
    return next((item for item in types if item not in GENERIC_AS_TYPES), types[0])


def format_ld_date(value: datetime.datetime) -> str:
    # We chop the timestamp to be identical to the timestamps returned by
    # Mastodon's API, because some clients like Toot! (for iOS) are especially
    # picky about timestamp parsing.
    return f"{value.strftime(DATETIME_MS_FORMAT)[:-4]}Z"


def parse_ld_date(value: str | None) -> datetime.datetime | None:
    if value is None:
        return None
    return parser.isoparse(value).replace(microsecond=0)


def get_first_image_url(data) -> str | None:
    """
    'icon' and 'image' fields might be a dict or a list. Return the first
    'url' for something that looks to be for an image.
    """
    if isinstance(data, list):
        for itm in data:
            if isinstance(itm, dict) and "url" in itm:
                return itm["url"]
    elif isinstance(data, dict):
        return data.get("url")
    return None


def get_ap_link(
    value, preferred_media_type: str | None = None
) -> tuple[str | None, dict]:
    """Return one URL and its Link/Object metadata from an AS url value.

    ActivityStreams permits URL values to be URI strings, embedded Link
    objects, or arrays of either. Prefer a requested media type (normally
    text/html for a status permalink), then fall back to the first usable
    value. The metadata is returned as well so callers can retain dimensions
    and media type information for icons and attachments.
    """

    candidates: list[tuple[str, dict]] = []

    def collect(item, inherited: dict | None = None) -> None:
        if isinstance(item, str):
            candidates.append((item, inherited or {}))
            return
        if isinstance(item, list):
            for child in item:
                collect(child, inherited)
            return
        if not isinstance(item, dict):
            return

        # AS Link uses href; Object subclasses usually use url.
        href = item.get("href")
        if isinstance(href, str):
            candidates.append((href, item))
        nested_url = item.get("url")
        if nested_url is not None:
            collect(nested_url, item)
        if not isinstance(href, str) and nested_url is None:
            object_id = item.get("id")
            if isinstance(object_id, str):
                candidates.append((object_id, item))

    collect(value)
    if not candidates:
        return None, {}
    if preferred_media_type:
        for url, metadata in candidates:
            media_type = metadata.get("mediaType")
            if (
                isinstance(media_type, str)
                and media_type.split(";", 1)[0].lower() == preferred_media_type
            ):
                return url, metadata
    return candidates[0]


def get_value_or_map(data, key, map_key):
    """
    Retrieves a value that can either be a top level key (like "name") or
    an entry in a map (like nameMap).
    """
    if key in data:
        return data[key]
    if map_key in data:
        if "und" in map_key:
            v = data[map_key]["und"]
        else:
            v = list(data[map_key].values())[0]
        return v[0] if isinstance(v, list) and len(v) else v
    raise ActivityPubFormatError(f"Cannot find {key} or {map_key}")


def media_type_from_filename(filename):
    _, extension = os.path.splitext(filename)
    if extension == ".png":
        return "image/png"
    elif extension in [".jpg", ".jpeg"]:
        return "image/jpeg"
    elif extension == ".gif":
        return "image/gif"
    elif extension == ".apng":
        return "image/apng"
    elif extension == ".webp":
        return "image/webp"
    else:
        return "application/octet-stream"


def get_language(data) -> str | None:
    """Detects and returns a document's language"""
    map_ = None
    if "contentMap" in data:
        map_ = data["contentMap"]
    elif "nameMap" in data:
        map_ = data["nameMap"]
    elif "summaryMap" in data:
        map_ = data["summaryMap"]

    if not map_:
        return None

    lang = list(map_.keys())[0]
    if not lang or lang == "und":
        return None

    lang = re.split("-|_", lang)[0]
    return lang.lower()
