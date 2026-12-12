"""SAML 2.0 SP-initiated SSO adapter (ADR-0043 §4, #1113).

Owned strictly by ``backend/app/auth/`` (ADR-0004): no module outside
``app/auth/`` parses SAML XML, verifies XMLDSig signatures, or builds SAML 2.0
AuthnRequests / SP Metadata.

Security posture (all fail closed → 401, INV-4):
* **SP-initiated only:** ``AuthnRequest`` over ``HTTP-Redirect`` binding;
  ``Response`` over ``HTTP-POST`` binding. Unsolicited IdP-initiated responses
  (missing/unknown ``InResponseTo``) are rejected.
* **XXE / DTD / Entity defense:** Strict pre-parse scan + hardened ``lxml``
  parser (``resolve_entities=False``, ``no_network=True``, ``load_dtd=False``,
  ``dtd_validation=False``, ``huge_tree=False``), size cap (512 KiB), and
  comment-free text/ID enforcement.
* **XML Signature Wrapping (XSW) defense:** Requires a root
  ``<samlp:Response>`` with unique ``@ID`` attributes across the whole document
  and **exactly one** ``<saml:Assertion>`` anywhere in the tree (which must be
  a direct child of ``<samlp:Response>``). Verifies an enveloped XMLDSig
  signature strictly over either the root ``<Response>`` or the single
  ``<Assertion>``, with Exclusive/Inclusive C14N and ``SHA-256``/``384``/``512``
  digests + ``RSA-SHA256+`` / ``ECDSA-SHA256+`` signatures (``SHA-1`` and
  unsigned responses/assertions are unconditionally rejected). All identity
  claims are extracted solely from the cryptographically verified subtree.
* **Protocol invariants:** Verifies ``StatusCode=Success``, ``Issuer``,
  ``AudienceRestriction``, ``SubjectConfirmationData/@Recipient``,
  ``InResponseTo``, ``NotBefore``/``NotOnOrAfter`` with bounded clock skew
  ``[0, 120]`` seconds, and certificate validity window.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import re
import secrets as pysecrets
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)
from lxml import etree

from app.auth.errors import InvalidTokenError
from app.core.errors import ValidationError

SAML_PROTOCOL_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
SAML_ASSERTION_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
SAML_METADATA_NS = "urn:oasis:names:tc:SAML:2.0:metadata"
XMLDSIG_NS = "http://www.w3.org/2000/09/xmldsig#"
EXC_C14N_NS = "http://www.w3.org/2001/10/xml-exc-c14n#"

BINDING_HTTP_REDIRECT = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
BINDING_HTTP_POST = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
STATUS_SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
CONFIRMATION_BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
DEFAULT_NAMEID_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"

TRANSFORM_ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
C14N_EXC = "http://www.w3.org/2001/10/xml-exc-c14n#"
C14N_EXC_COMMENTS = "http://www.w3.org/2001/10/xml-exc-c14n#WithComments"
C14N_INC = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
C14N_INC_COMMENTS = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments"

ALLOWED_C14N_ALGORITHMS: frozenset[str] = frozenset(
    {C14N_EXC, C14N_EXC_COMMENTS, C14N_INC, C14N_INC_COMMENTS}
)
ALLOWED_TRANSFORMS: frozenset[str] = frozenset({TRANSFORM_ENVELOPED}) | ALLOWED_C14N_ALGORITHMS

DIGEST_ALGORITHMS: dict[str, str] = {
    "http://www.w3.org/2001/04/xmlenc#sha256": "sha256",
    "http://www.w3.org/2001/04/xmldsig-more#sha384": "sha384",
    "http://www.w3.org/2001/04/xmlenc#sha512": "sha512",
}

RSA_SIGNATURE_ALGORITHMS: dict[str, type[hashes.HashAlgorithm]] = {
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": hashes.SHA256,
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": hashes.SHA384,
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": hashes.SHA512,
}

ECDSA_SIGNATURE_ALGORITHMS: dict[str, type[hashes.HashAlgorithm]] = {
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256": hashes.SHA256,
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha384": hashes.SHA384,
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha512": hashes.SHA512,
}

ALLOWED_SIGNATURE_ALGORITHMS: frozenset[str] = frozenset(
    set(RSA_SIGNATURE_ALGORITHMS) | set(ECDSA_SIGNATURE_ALGORITHMS)
)

_MAX_SAML_XML_BYTES = 512 * 1024
_MAX_B64_BYTES = 768 * 1024
_FORBIDDEN_XML_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_DEFAULT_EMAIL_ATTRS = (
    "email",
    "mail",
    "emailAddress",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    "urn:oid:0.9.2342.19200300.100.1.3",
)
_DEFAULT_NAME_ATTRS = (
    "displayName",
    "display_name",
    "name",
    "cn",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
)
_DEFAULT_ROLE_ATTRS = (
    "roles",
    "groups",
    "Role",
    "http://schemas.microsoft.com/ws/2008/06/identity/claims/role",
    "http://schemas.xmlsoap.org/claims/Group",
)


class SamlAuthError(InvalidTokenError):
    """Fail-closed SAML 2.0 authentication error (maps to generic 401, INV-4).

    Carries a safe internal ``reason`` discriminator for trusted-tenant
    ``auth.login_failed`` audit metadata while keeping the HTTP response generic.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__("SSO authentication failed.")


@dataclass(frozen=True, slots=True)
class SamlAuthnRequestResult:
    """Generated SP-initiated SAML 2.0 AuthnRequest and HTTP-Redirect URL."""

    request_id: str
    redirect_url: str
    xml: str


@dataclass(frozen=True, slots=True)
class ParsedIdpMetadata:
    """Validated subset of a SAML 2.0 IdP ``EntityDescriptor`` metadata document."""

    entity_id: str
    sso_url: str
    certificates: tuple[str, ...]
    nameid_format: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedSamlIdentity:
    """Cryptographically verified identity extracted from a SAML 2.0 assertion."""

    subject: str
    email: str
    name: str | None
    raw_roles: tuple[str, ...]
    assertion_id: str
    not_on_or_after: datetime


# --- XML parsing & X.509 helpers --------------------------------------------


def _q(ns: str, local: str) -> str:
    return f"{{{ns}}}{local}"


def _parse_xml_strict(raw: bytes, *, for_auth: bool = True) -> Any:
    """Parse XML with DTD, external entities, and network access strictly disabled."""
    if not raw or len(raw) > _MAX_SAML_XML_BYTES:
        if for_auth:
            raise SamlAuthError("saml_xml_invalid_size")
        raise ValidationError("SAML XML exceeds maximum allowed size.", code="invalid_saml_xml")

    if b"\x00" in raw or _FORBIDDEN_XML_RE.search(raw):
        if for_auth:
            raise SamlAuthError("saml_xml_xxe_rejected")
        raise ValidationError(
            "SAML XML must not contain DOCTYPE or ENTITY declarations.",
            code="saml_xml_xxe_rejected",
        )

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
        huge_tree=False,
        remove_comments=False,
        collect_ids=False,
    )
    try:
        root = etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as exc:
        if for_auth:
            raise SamlAuthError("saml_xml_malformed") from exc
        raise ValidationError("SAML XML is malformed.", code="invalid_saml_xml") from exc

    docinfo = root.getroottree().docinfo
    if docinfo is not None and docinfo.doctype:
        if for_auth:
            raise SamlAuthError("saml_xml_xxe_rejected")
        raise ValidationError(
            "SAML XML must not contain DOCTYPE declarations.",
            code="saml_xml_xxe_rejected",
        )
    return root


def _decode_saml_response_b64(saml_response_b64: str) -> bytes:
    cleaned = saml_response_b64.strip()
    if not cleaned or len(cleaned) > _MAX_B64_BYTES:
        raise SamlAuthError("saml_response_invalid")
    try:
        return base64.b64decode(cleaned, validate=True)
    except Exception as exc:  # noqa: BLE001 — base64 decoding errors fail closed
        raise SamlAuthError("saml_response_invalid_base64") from exc


def _normalize_cert_pem(raw_cert: str) -> str:
    """Accept either PEM text or bare base64 DER and return canonical PEM."""
    text = raw_cert.strip()
    if not text:
        raise ValidationError("SAML IdP certificate must not be empty.", code="invalid_saml_cert")
    if "-----BEGIN CERTIFICATE-----" not in text:
        b64_body = re.sub(r"\s+", "", text)
        lines = [b64_body[i : i + 64] for i in range(0, len(b64_body), 64)]
        text = "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"
    try:
        cert = x509.load_pem_x509_certificate(text.encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(
            "Invalid X.509 PEM certificate in saml_idp_certs.",
            code="invalid_saml_cert",
        ) from exc
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def validate_pem_certificates(certs: Sequence[str]) -> tuple[str, ...]:
    """Validate and canonicalize a non-empty ordered sequence of IdP X.509 PEM certs."""
    if not certs:
        raise ValidationError(
            "At least one valid X.509 PEM certificate is required in saml_idp_certs.",
            code="saml_certs_required",
        )
    normalized = tuple(_normalize_cert_pem(c) for c in certs)
    return normalized


def load_active_certificates(
    certs_pem: Sequence[str], *, now: datetime | None = None
) -> list[x509.Certificate]:
    """Load configured X.509 certs and return those currently within their validity window."""
    check_time = now if now is not None else datetime.now(UTC)
    active: list[x509.Certificate] = []
    for raw in certs_pem:
        try:
            cert = x509.load_pem_x509_certificate(raw.encode("ascii"))
        except Exception:  # noqa: BLE001
            continue
        if cert.not_valid_before_utc <= check_time <= cert.not_valid_after_utc:
            active.append(cert)
    return active


def _parse_saml_timestamp(raw: str | None, *, field: str) -> datetime:
    if not raw or not raw.strip():
        raise SamlAuthError(f"missing_{field}")
    value = raw.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SamlAuthError(f"invalid_{field}") from exc
    if parsed.tzinfo is None:
        raise SamlAuthError(f"invalid_{field}")
    return parsed.astimezone(UTC)


def _strict_text(elem: Any, *, field: str) -> str:
    """Return text of ``elem`` while rejecting comment/child-element splitting attacks."""
    for child in elem:
        if isinstance(child, etree._Comment):
            raise SamlAuthError(f"xml_comment_in_{field}")
        raise SamlAuthError(f"unexpected_child_in_{field}")
    return (elem.text or "").strip()


# --- Metadata & AuthnRequest generation -------------------------------------


def parse_idp_metadata_xml(raw_xml: str | bytes) -> ParsedIdpMetadata:
    """Parse IdP SAML 2.0 metadata XML (XXE-safe) into entity ID, SSO URL, and PEM certs."""
    raw_bytes = raw_xml.encode("utf-8") if isinstance(raw_xml, str) else raw_xml
    root = _parse_xml_strict(raw_bytes, for_auth=False)

    entity_desc: Any = None
    if root.tag == _q(SAML_METADATA_NS, "EntityDescriptor"):
        entity_desc = root
    elif root.tag == _q(SAML_METADATA_NS, "EntitiesDescriptor"):
        entity_desc = root.find(_q(SAML_METADATA_NS, "EntityDescriptor"))

    if entity_desc is None:
        raise ValidationError(
            "SAML metadata must contain an EntityDescriptor root element.",
            code="invalid_saml_metadata",
        )

    entity_id = (entity_desc.get("entityID") or "").strip()
    if not entity_id:
        raise ValidationError(
            "SAML metadata EntityDescriptor is missing entityID.",
            code="invalid_saml_metadata",
        )

    idp_desc = entity_desc.find(_q(SAML_METADATA_NS, "IDPSSODescriptor"))
    if idp_desc is None:
        raise ValidationError(
            "SAML metadata is missing IDPSSODescriptor.",
            code="invalid_saml_metadata",
        )

    sso_url: str | None = None
    for sso_elem in idp_desc.findall(_q(SAML_METADATA_NS, "SingleSignOnService")):
        binding = (sso_elem.get("Binding") or "").strip()
        location = (sso_elem.get("Location") or "").strip()
        if binding == BINDING_HTTP_REDIRECT and location:
            sso_url = location
            break
    if sso_url is None:
        raise ValidationError(
            "SAML metadata IDPSSODescriptor has no HTTP-Redirect SingleSignOnService.",
            code="invalid_saml_metadata",
        )

    certs_raw: list[str] = []
    for kd in idp_desc.findall(_q(SAML_METADATA_NS, "KeyDescriptor")):
        use = (kd.get("use") or "signing").strip().lower()
        if use not in ("signing", ""):
            continue
        for x509_cert in kd.findall(f".//{_q(XMLDSIG_NS, 'X509Certificate')}"):
            text = (x509_cert.text or "").strip()
            if text:
                certs_raw.append(text)
    certs = validate_pem_certificates(certs_raw)

    nameid_elem = idp_desc.find(_q(SAML_METADATA_NS, "NameIDFormat"))
    nameid_format = (nameid_elem.text or "").strip() or None if nameid_elem is not None else None

    return ParsedIdpMetadata(
        entity_id=entity_id,
        sso_url=sso_url,
        certificates=certs,
        nameid_format=nameid_format,
    )


def build_sp_metadata_xml(
    *,
    sp_entity_id: str,
    acs_url: str,
    nameid_format: str | None = None,
) -> str:
    """Build standard SAML 2.0 SP EntityDescriptor XML for IdP import."""
    nsmap = {"md": SAML_METADATA_NS}
    entity = etree.Element(
        _q(SAML_METADATA_NS, "EntityDescriptor"),
        nsmap=nsmap,
        attrib={"entityID": sp_entity_id},
    )
    sp = etree.SubElement(
        entity,
        _q(SAML_METADATA_NS, "SPSSODescriptor"),
        attrib={
            "AuthnRequestsSigned": "false",
            "WantAssertionsSigned": "true",
            "protocolSupportEnumeration": SAML_PROTOCOL_NS,
        },
    )
    nif = etree.SubElement(sp, _q(SAML_METADATA_NS, "NameIDFormat"))
    nif.text = (nameid_format or DEFAULT_NAMEID_FORMAT).strip()
    etree.SubElement(
        sp,
        _q(SAML_METADATA_NS, "AssertionConsumerService"),
        attrib={
            "Binding": BINDING_HTTP_POST,
            "Location": acs_url,
            "index": "0",
            "isDefault": "true",
        },
    )
    raw: bytes = etree.tostring(entity, xml_declaration=True, encoding="UTF-8", pretty_print=False)
    return raw.decode("utf-8")


def build_authn_request(
    *,
    sp_entity_id: str,
    acs_url: str,
    idp_sso_url: str,
    nameid_format: str | None = None,
    relay_state: str | None = None,
    now: datetime | None = None,
) -> SamlAuthnRequestResult:
    """Build a SAML 2.0 ``AuthnRequest`` and HTTP-Redirect URL (RFC 1951 deflate)."""
    request_id = f"_lumen_{pysecrets.token_hex(24)}"
    instant = (now if now is not None else datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")

    nsmap = {"samlp": SAML_PROTOCOL_NS, "saml": SAML_ASSERTION_NS}
    authn = etree.Element(
        _q(SAML_PROTOCOL_NS, "AuthnRequest"),
        nsmap=nsmap,
        attrib={
            "ID": request_id,
            "Version": "2.0",
            "IssueInstant": instant,
            "Destination": idp_sso_url,
            "AssertionConsumerServiceURL": acs_url,
            "ProtocolBinding": BINDING_HTTP_POST,
        },
    )
    issuer = etree.SubElement(authn, _q(SAML_ASSERTION_NS, "Issuer"))
    issuer.text = sp_entity_id
    etree.SubElement(
        authn,
        _q(SAML_PROTOCOL_NS, "NameIDPolicy"),
        attrib={
            "Format": (nameid_format or DEFAULT_NAMEID_FORMAT).strip(),
            "AllowCreate": "true",
        },
    )

    xml_bytes: bytes = etree.tostring(authn, xml_declaration=False, encoding="UTF-8")
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    deflated = compressor.compress(xml_bytes) + compressor.flush()
    encoded_request = base64.b64encode(deflated).decode("ascii")

    params: dict[str, str] = {"SAMLRequest": encoded_request}
    if relay_state:
        params["RelayState"] = relay_state
    sep = "&" if "?" in idp_sso_url else "?"
    redirect_url = f"{idp_sso_url}{sep}{urlencode(params)}"

    return SamlAuthnRequestResult(
        request_id=request_id,
        redirect_url=redirect_url,
        xml=xml_bytes.decode("utf-8"),
    )


# --- Canonicalization & XMLDSig signing / verification ----------------------


def _c14n_bytes(
    element: Any,
    *,
    algorithm: str,
    inclusive_prefixes: list[str] | None = None,
) -> bytes:
    exclusive = algorithm in (C14N_EXC, C14N_EXC_COMMENTS)
    with_comments = algorithm in (C14N_EXC_COMMENTS, C14N_INC_COMMENTS)
    kwargs: dict[str, Any] = {
        "method": "c14n",
        "exclusive": exclusive,
        "with_comments": with_comments,
    }
    if exclusive and inclusive_prefixes:
        kwargs["inclusive_ns_prefixes"] = inclusive_prefixes
    result: bytes = etree.tostring(element, **kwargs)
    return result


def _extract_inclusive_prefixes(parent_elem: Any) -> list[str] | None:
    inc = parent_elem.find(_q(EXC_C14N_NS, "InclusiveNamespaces"))
    if inc is None:
        return None
    prefix_list = (inc.get("PrefixList") or "").strip()
    if not prefix_list:
        return None
    return [p for p in prefix_list.split() if p]


def _ecdsa_raw_to_der(raw_sig: bytes, key_size_bits: int) -> bytes:
    coord_len = (key_size_bits + 7) // 8
    if len(raw_sig) != 2 * coord_len:
        raise SamlAuthError("invalid_ecdsa_signature_length")
    r = int.from_bytes(raw_sig[:coord_len], "big")
    s = int.from_bytes(raw_sig[coord_len:], "big")
    return encode_dss_signature(r, s)


def _ecdsa_der_to_raw(der_sig: bytes, key_size_bits: int) -> bytes:
    coord_len = (key_size_bits + 7) // 8
    r, s = decode_dss_signature(der_sig)
    return r.to_bytes(coord_len, "big") + s.to_bytes(coord_len, "big")


def sign_saml_xml(
    xml_bytes: bytes,
    *,
    target_id: str,
    private_key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey,
    certificate_pem: str,
    signature_algorithm: str = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256",
    digest_algorithm: str = "http://www.w3.org/2001/04/xmlenc#sha256",
) -> bytes:
    """Attach an enveloped XMLDSig signature (Exclusive C14N) to ``target_id``.

    Places ``<ds:Signature>`` right after ``<saml:Issuer>`` (per SAML 2.0 schema
    order) inside the element whose ``@ID`` equals ``target_id``.
    """
    if signature_algorithm not in ALLOWED_SIGNATURE_ALGORITHMS:
        raise ValueError(f"Unsupported signature algorithm: {signature_algorithm}")
    digest_name = DIGEST_ALGORITHMS.get(digest_algorithm)
    if digest_name is None:
        raise ValueError(f"Unsupported digest algorithm: {digest_algorithm}")

    root = _parse_xml_strict(xml_bytes, for_auth=False)
    matches = [el for el in root.iter() if el.get("ID") == target_id]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one element with ID={target_id!r}")
    target = matches[0]

    # Compute reference digest over the target before inserting <ds:Signature>.
    target_c14n = _c14n_bytes(target, algorithm=C14N_EXC)
    digest_b64 = base64.b64encode(hashlib.new(digest_name, target_c14n).digest()).decode("ascii")

    # Build <ds:Signature>
    sig_elem = etree.Element(_q(XMLDSIG_NS, "Signature"), nsmap={"ds": XMLDSIG_NS})
    signed_info = etree.SubElement(sig_elem, _q(XMLDSIG_NS, "SignedInfo"))
    etree.SubElement(
        signed_info,
        _q(XMLDSIG_NS, "CanonicalizationMethod"),
        attrib={"Algorithm": C14N_EXC},
    )
    etree.SubElement(
        signed_info,
        _q(XMLDSIG_NS, "SignatureMethod"),
        attrib={"Algorithm": signature_algorithm},
    )
    ref = etree.SubElement(
        signed_info, _q(XMLDSIG_NS, "Reference"), attrib={"URI": f"#{target_id}"}
    )
    transforms = etree.SubElement(ref, _q(XMLDSIG_NS, "Transforms"))
    etree.SubElement(
        transforms,
        _q(XMLDSIG_NS, "Transform"),
        attrib={"Algorithm": TRANSFORM_ENVELOPED},
    )
    etree.SubElement(
        transforms,
        _q(XMLDSIG_NS, "Transform"),
        attrib={"Algorithm": C14N_EXC},
    )
    etree.SubElement(ref, _q(XMLDSIG_NS, "DigestMethod"), attrib={"Algorithm": digest_algorithm})
    digest_val = etree.SubElement(ref, _q(XMLDSIG_NS, "DigestValue"))
    digest_val.text = digest_b64

    # Insert into target before canonicalizing SignedInfo so ancestor namespaces match.
    issuer = target.find(_q(SAML_ASSERTION_NS, "Issuer"))
    insert_idx = target.index(issuer) + 1 if issuer is not None else 0
    target.insert(insert_idx, sig_elem)

    signed_info_c14n = _c14n_bytes(signed_info, algorithm=C14N_EXC)
    if signature_algorithm in RSA_SIGNATURE_ALGORITHMS:
        if not isinstance(private_key, rsa.RSAPrivateKey):
            raise ValueError("RSA signature algorithm requires an RSA private key.")
        hash_cls = RSA_SIGNATURE_ALGORITHMS[signature_algorithm]
        raw_sig = private_key.sign(signed_info_c14n, padding.PKCS1v15(), hash_cls())
    else:
        if not isinstance(private_key, ec.EllipticCurvePrivateKey):
            raise ValueError("ECDSA signature algorithm requires an EC private key.")
        hash_cls = ECDSA_SIGNATURE_ALGORITHMS[signature_algorithm]
        der_sig = private_key.sign(signed_info_c14n, ec.ECDSA(hash_cls()))
        raw_sig = _ecdsa_der_to_raw(der_sig, private_key.key_size)

    sig_val = etree.SubElement(sig_elem, _q(XMLDSIG_NS, "SignatureValue"))
    sig_val.text = base64.b64encode(raw_sig).decode("ascii")

    key_info = etree.SubElement(sig_elem, _q(XMLDSIG_NS, "KeyInfo"))
    x509_data = etree.SubElement(key_info, _q(XMLDSIG_NS, "X509Data"))
    x509_cert_elem = etree.SubElement(x509_data, _q(XMLDSIG_NS, "X509Certificate"))
    cert_lines = [
        line.strip()
        for line in certificate_pem.strip().splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    x509_cert_elem.text = "".join(cert_lines)

    out: bytes = etree.tostring(root, xml_declaration=False, encoding="UTF-8")
    return out


def _verify_signature_cryptographically(
    *,
    signed_info_c14n: bytes,
    signature_bytes: bytes,
    signature_algorithm: str,
    active_certs: Sequence[x509.Certificate],
) -> bool:
    for cert in active_certs:
        pub = cert.public_key()
        try:
            if signature_algorithm in RSA_SIGNATURE_ALGORITHMS and isinstance(
                pub, rsa.RSAPublicKey
            ):
                hash_cls = RSA_SIGNATURE_ALGORITHMS[signature_algorithm]
                pub.verify(signature_bytes, signed_info_c14n, padding.PKCS1v15(), hash_cls())
                return True
            if signature_algorithm in ECDSA_SIGNATURE_ALGORITHMS and isinstance(
                pub, ec.EllipticCurvePublicKey
            ):
                hash_cls = ECDSA_SIGNATURE_ALGORITHMS[signature_algorithm]
                der_sig = _ecdsa_raw_to_der(signature_bytes, pub.key_size)
                pub.verify(der_sig, signed_info_c14n, ec.ECDSA(hash_cls()))
                return True
        except (InvalidSignature, SamlAuthError, ValueError):
            continue
    return False


def _verify_enveloped_signature(
    *,
    root: Any,
    target_elem: Any,
    sig_elem: Any,
    active_certs: Sequence[x509.Certificate],
) -> None:
    """Verify an enveloped XMLDSig signature directly attached to ``target_elem``."""
    target_id = (target_elem.get("ID") or "").strip()
    if not target_id:
        raise SamlAuthError("signed_element_missing_id")

    signed_info = sig_elem.find(_q(XMLDSIG_NS, "SignedInfo"))
    sig_value_elem = sig_elem.find(_q(XMLDSIG_NS, "SignatureValue"))
    if signed_info is None or sig_value_elem is None:
        raise SamlAuthError("malformed_signature")

    c14n_elem = signed_info.find(_q(XMLDSIG_NS, "CanonicalizationMethod"))
    sig_method_elem = signed_info.find(_q(XMLDSIG_NS, "SignatureMethod"))
    if c14n_elem is None or sig_method_elem is None:
        raise SamlAuthError("malformed_signature")

    c14n_alg = (c14n_elem.get("Algorithm") or "").strip()
    if c14n_alg not in ALLOWED_C14N_ALGORITHMS:
        raise SamlAuthError("unsupported_c14n_algorithm")
    c14n_prefixes = _extract_inclusive_prefixes(c14n_elem)

    sig_alg = (sig_method_elem.get("Algorithm") or "").strip()
    if sig_alg not in ALLOWED_SIGNATURE_ALGORITHMS:
        raise SamlAuthError("disallowed_signature_algorithm")

    references = signed_info.findall(_q(XMLDSIG_NS, "Reference"))
    if len(references) != 1:
        raise SamlAuthError("invalid_signature_reference_count")
    ref = references[0]

    ref_uri = (ref.get("URI") or "").strip()
    if ref_uri != f"#{target_id}":
        raise SamlAuthError("signature_reference_mismatch")

    transforms_elem = ref.find(_q(XMLDSIG_NS, "Transforms"))
    if transforms_elem is None:
        raise SamlAuthError("missing_signature_transforms")
    transforms = transforms_elem.findall(_q(XMLDSIG_NS, "Transform"))
    if not transforms:
        raise SamlAuthError("missing_signature_transforms")

    has_enveloped = False
    ref_c14n_alg = C14N_EXC
    ref_c14n_prefixes: list[str] | None = None
    for t in transforms:
        t_alg = (t.get("Algorithm") or "").strip()
        if t_alg not in ALLOWED_TRANSFORMS:
            raise SamlAuthError("disallowed_signature_transform")
        if t_alg == TRANSFORM_ENVELOPED:
            has_enveloped = True
        elif t_alg in ALLOWED_C14N_ALGORITHMS:
            ref_c14n_alg = t_alg
            ref_c14n_prefixes = _extract_inclusive_prefixes(t)
    if not has_enveloped:
        raise SamlAuthError("missing_enveloped_transform")

    digest_method_elem = ref.find(_q(XMLDSIG_NS, "DigestMethod"))
    digest_value_elem = ref.find(_q(XMLDSIG_NS, "DigestValue"))
    if digest_method_elem is None or digest_value_elem is None:
        raise SamlAuthError("malformed_signature_digest")

    digest_alg = (digest_method_elem.get("Algorithm") or "").strip()
    digest_name = DIGEST_ALGORITHMS.get(digest_alg)
    if digest_name is None:
        raise SamlAuthError("disallowed_digest_algorithm")

    try:
        expected_digest = base64.b64decode(
            re.sub(r"\s+", "", digest_value_elem.text or ""), validate=True
        )
    except Exception as exc:  # noqa: BLE001
        raise SamlAuthError("malformed_signature_digest") from exc

    # Clone root so ancestor namespaces are preserved accurately during C14N,
    # then locate the cloned target by its verified unique ID and remove its
    # direct-child <ds:Signature>.
    cloned_root = copy.deepcopy(root)
    cloned_matches = [el for el in cloned_root.iter() if el.get("ID") == target_id]
    if len(cloned_matches) != 1:
        raise SamlAuthError("duplicate_xml_id")
    cloned_target = cloned_matches[0]
    cloned_sigs = cloned_target.findall(_q(XMLDSIG_NS, "Signature"))
    if len(cloned_sigs) != 1:
        raise SamlAuthError("unexpected_signature_structure")
    cloned_target.remove(cloned_sigs[0])

    canonical_target = _c14n_bytes(
        cloned_target, algorithm=ref_c14n_alg, inclusive_prefixes=ref_c14n_prefixes
    )
    computed_digest = hashlib.new(digest_name, canonical_target).digest()
    if not hmac.compare_digest(computed_digest, expected_digest):
        raise SamlAuthError("signature_digest_mismatch")

    try:
        sig_bytes = base64.b64decode(re.sub(r"\s+", "", sig_value_elem.text or ""), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise SamlAuthError("malformed_signature_value") from exc

    signed_info_c14n = _c14n_bytes(
        signed_info, algorithm=c14n_alg, inclusive_prefixes=c14n_prefixes
    )
    if not _verify_signature_cryptographically(
        signed_info_c14n=signed_info_c14n,
        signature_bytes=sig_bytes,
        signature_algorithm=sig_alg,
        active_certs=active_certs,
    ):
        raise SamlAuthError("invalid_signature")


# --- Public SAML Response inspection & verification -------------------------


def extract_in_response_to(saml_response_b64: str) -> str:
    """Safely extract ``InResponseTo`` from a base64 SAMLResponse (XXE-hardened).

    Rejects unsolicited IdP-initiated responses (missing ``InResponseTo``)
    before any state lookup or DB query.
    """
    raw_xml = _decode_saml_response_b64(saml_response_b64)
    root = _parse_xml_strict(raw_xml, for_auth=True)
    if root.tag != _q(SAML_PROTOCOL_NS, "Response"):
        raise SamlAuthError("saml_invalid_root")

    resp_irt = (root.get("InResponseTo") or "").strip()
    if resp_irt:
        return resp_irt

    # Some IdPs set InResponseTo only on SubjectConfirmationData.
    assertions = root.findall(_q(SAML_ASSERTION_NS, "Assertion"))
    if len(assertions) == 1:
        scd = assertions[0].find(
            f"{_q(SAML_ASSERTION_NS, 'Subject')}/"
            f"{_q(SAML_ASSERTION_NS, 'SubjectConfirmation')}/"
            f"{_q(SAML_ASSERTION_NS, 'SubjectConfirmationData')}"
        )
        if scd is not None:
            scd_irt = (scd.get("InResponseTo") or "").strip()
            if scd_irt:
                return scd_irt

    raise SamlAuthError("unsolicited_saml_response")


def _extract_attributes(assertion: Any) -> dict[str, list[str]]:
    attrs: dict[str, list[str]] = {}
    for stmt in assertion.findall(_q(SAML_ASSERTION_NS, "AttributeStatement")):
        for attr in stmt.findall(_q(SAML_ASSERTION_NS, "Attribute")):
            name = (attr.get("Name") or "").strip()
            if not name:
                continue
            values: list[str] = []
            for val_elem in attr.findall(_q(SAML_ASSERTION_NS, "AttributeValue")):
                text = _strict_text(val_elem, field="attribute_value")
                if text:
                    values.append(text)
            if values:
                attrs.setdefault(name, []).extend(values)
    return attrs


def _first_attr(attrs: Mapping[str, list[str]], names: Sequence[str]) -> str | None:
    for name in names:
        vals = attrs.get(name)
        if vals:
            return vals[0]
    return None


def _all_attrs(attrs: Mapping[str, list[str]], names: Sequence[str]) -> tuple[str, ...]:
    collected: list[str] = []
    for name in names:
        for val in attrs.get(name, ()):
            if val and val not in collected:
                collected.append(val)
    return tuple(collected)


def verify_saml_response(
    *,
    saml_response_b64: str,
    expected_idp_entity_id: str,
    expected_sp_entity_id: str,
    expected_acs_url: str,
    expected_in_response_to: str,
    idp_certs_pem: Sequence[str],
    clock_skew_seconds: int = 60,
    attribute_mapping: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> VerifiedSamlIdentity:
    """Strictly verify a SAML 2.0 HTTP-POST Response and return its identity.

    Every failure raises :class:`SamlAuthError` (401, INV-4).
    """
    check_time = now if now is not None else datetime.now(UTC)
    skew = max(0, min(int(clock_skew_seconds), 120))

    raw_xml = _decode_saml_response_b64(saml_response_b64)
    root = _parse_xml_strict(raw_xml, for_auth=True)

    # 1. Root element check & global unique @ID enforcement (XSW defense).
    if root.tag != _q(SAML_PROTOCOL_NS, "Response"):
        raise SamlAuthError("saml_invalid_root")

    response_id = (root.get("ID") or "").strip()
    if not response_id:
        raise SamlAuthError("saml_missing_response_id")

    seen_ids: set[str] = set()
    for elem in root.iter():
        if isinstance(elem, etree._Comment):
            continue
        eid = elem.get("ID")
        if eid is not None:
            eid_s = eid.strip()
            if not eid_s or eid_s in seen_ids:
                raise SamlAuthError("duplicate_xml_id")
            seen_ids.add(eid_s)

    # 2. Enforce exactly ONE Assertion in the entire document, as direct child of Response.
    all_assertions = root.findall(f".//{_q(SAML_ASSERTION_NS, 'Assertion')}")
    direct_assertions = root.findall(_q(SAML_ASSERTION_NS, "Assertion"))
    if (
        len(all_assertions) != 1
        or len(direct_assertions) != 1
        or all_assertions[0] is not direct_assertions[0]
    ):
        raise SamlAuthError("saml_invalid_assertion_count")
    assertion = direct_assertions[0]

    # Reject encrypted assertions cleanly (not configured unless decryption key exists).
    if root.findall(f".//{_q(SAML_ASSERTION_NS, 'EncryptedAssertion')}"):
        raise SamlAuthError("saml_encrypted_assertion_unsupported")

    # 3. Verify StatusCode == Success.
    status_code = root.find(
        f"{_q(SAML_PROTOCOL_NS, 'Status')}/{_q(SAML_PROTOCOL_NS, 'StatusCode')}"
    )
    if status_code is None or (status_code.get("Value") or "").strip() != STATUS_SUCCESS:
        raise SamlAuthError("saml_status_not_success")

    # 4. Verify cryptographic XMLDSig signature (strictly on Response or Assertion).
    active_certs = load_active_certificates(idp_certs_pem, now=check_time)
    if not active_certs:
        raise SamlAuthError("saml_no_valid_idp_cert")

    all_signatures = root.findall(f".//{_q(XMLDSIG_NS, 'Signature')}")
    response_sigs = root.findall(_q(XMLDSIG_NS, "Signature"))
    assertion_sigs = assertion.findall(_q(XMLDSIG_NS, "Signature"))

    if not all_signatures:
        raise SamlAuthError("saml_unsigned_response")

    # Reject unexpected signatures hidden inside Extensions/Objects/etc.
    valid_direct_sigs = len(response_sigs) + len(assertion_sigs)
    if (
        len(all_signatures) != valid_direct_sigs
        or len(response_sigs) > 1
        or len(assertion_sigs) > 1
    ):
        raise SamlAuthError("saml_unexpected_signature_placement")

    if assertion_sigs:
        _verify_enveloped_signature(
            root=root,
            target_elem=assertion,
            sig_elem=assertion_sigs[0],
            active_certs=active_certs,
        )
    if response_sigs:
        _verify_enveloped_signature(
            root=root,
            target_elem=root,
            sig_elem=response_sigs[0],
            active_certs=active_certs,
        )

    # 5. Response-level Destination / InResponseTo / Issuer checks.
    destination = (root.get("Destination") or "").strip()
    if destination and destination != expected_acs_url:
        raise SamlAuthError("saml_destination_mismatch")

    resp_irt = (root.get("InResponseTo") or "").strip()
    if resp_irt and not pysecrets.compare_digest(resp_irt, expected_in_response_to):
        raise SamlAuthError("saml_in_response_to_mismatch")

    resp_issuer = root.find(_q(SAML_ASSERTION_NS, "Issuer"))
    if resp_issuer is not None:
        if _strict_text(resp_issuer, field="response_issuer") != expected_idp_entity_id:
            raise SamlAuthError("saml_issuer_mismatch")

    # 6. Assertion-level checks (solely from the verified Assertion subtree).
    assertion_id = (assertion.get("ID") or "").strip()
    if not assertion_id:
        raise SamlAuthError("saml_missing_assertion_id")

    assertion_issuer = assertion.find(_q(SAML_ASSERTION_NS, "Issuer"))
    if (
        assertion_issuer is None
        or _strict_text(assertion_issuer, field="assertion_issuer") != expected_idp_entity_id
    ):
        raise SamlAuthError("saml_issuer_mismatch")

    # 7. Subject + Bearer SubjectConfirmationData (Recipient, InResponseTo, NotOnOrAfter).
    subject_elem = assertion.find(_q(SAML_ASSERTION_NS, "Subject"))
    if subject_elem is None:
        raise SamlAuthError("saml_missing_subject")

    bearer_conf = None
    for conf in subject_elem.findall(_q(SAML_ASSERTION_NS, "SubjectConfirmation")):
        if (conf.get("Method") or "").strip() == CONFIRMATION_BEARER:
            bearer_conf = conf
            break
    if bearer_conf is None:
        raise SamlAuthError("saml_missing_bearer_confirmation")

    scd = bearer_conf.find(_q(SAML_ASSERTION_NS, "SubjectConfirmationData"))
    if scd is None:
        raise SamlAuthError("saml_missing_subject_confirmation_data")

    recipient = (scd.get("Recipient") or "").strip()
    if recipient != expected_acs_url:
        raise SamlAuthError("saml_recipient_mismatch")

    scd_irt = (scd.get("InResponseTo") or "").strip()
    if not scd_irt or not pysecrets.compare_digest(scd_irt, expected_in_response_to):
        raise SamlAuthError("saml_in_response_to_mismatch")

    scd_not_on_or_after = _parse_saml_timestamp(
        scd.get("NotOnOrAfter"), field="subject_not_on_or_after"
    )
    if check_time.timestamp() >= scd_not_on_or_after.timestamp() + skew:
        raise SamlAuthError("saml_subject_confirmation_expired")

    # 8. Conditions (NotBefore, NotOnOrAfter, AudienceRestriction).
    conditions = assertion.find(_q(SAML_ASSERTION_NS, "Conditions"))
    if conditions is None:
        raise SamlAuthError("saml_missing_conditions")

    cond_not_before_raw = conditions.get("NotBefore")
    if cond_not_before_raw is not None:
        cond_not_before = _parse_saml_timestamp(cond_not_before_raw, field="not_before")
        if check_time.timestamp() + skew < cond_not_before.timestamp():
            raise SamlAuthError("saml_assertion_not_yet_valid")

    cond_not_on_or_after = _parse_saml_timestamp(
        conditions.get("NotOnOrAfter"), field="not_on_or_after"
    )
    if check_time.timestamp() - skew >= cond_not_on_or_after.timestamp():
        raise SamlAuthError("saml_assertion_expired")

    audiences: set[str] = set()
    for restriction in conditions.findall(_q(SAML_ASSERTION_NS, "AudienceRestriction")):
        for aud_elem in restriction.findall(_q(SAML_ASSERTION_NS, "Audience")):
            aud_text = _strict_text(aud_elem, field="audience")
            if aud_text:
                audiences.add(aud_text)
    if expected_sp_entity_id not in audiences:
        raise SamlAuthError("saml_audience_mismatch")

    # 9. Identity attribute extraction from the verified Assertion.
    attrs = _extract_attributes(assertion)
    mapping = dict(attribute_mapping or {})

    name_id_elem = subject_elem.find(_q(SAML_ASSERTION_NS, "NameID"))
    name_id = _strict_text(name_id_elem, field="name_id") if name_id_elem is not None else ""

    ext_id_attr = mapping.get("external_id")
    subject_val = ((_first_attr(attrs, (ext_id_attr,)) if ext_id_attr else None) or name_id).strip()
    if not subject_val:
        raise SamlAuthError("saml_missing_subject_identifier")

    email_attr = mapping.get("email")
    email_candidates = (email_attr, *_DEFAULT_EMAIL_ATTRS) if email_attr else _DEFAULT_EMAIL_ATTRS
    raw_email = _first_attr(attrs, email_candidates)
    if not raw_email and "@" in name_id:
        raw_email = name_id
    if not raw_email or "@" not in raw_email:
        raise SamlAuthError("saml_missing_email")
    email = raw_email.strip().casefold()

    name_attr = mapping.get("display_name")
    name_candidates = (name_attr, *_DEFAULT_NAME_ATTRS) if name_attr else _DEFAULT_NAME_ATTRS
    display_name = _first_attr(attrs, name_candidates)

    roles_attr = mapping.get("groups") or mapping.get("roles")
    role_candidates = (roles_attr, *_DEFAULT_ROLE_ATTRS) if roles_attr else _DEFAULT_ROLE_ATTRS
    raw_roles = _all_attrs(attrs, role_candidates)

    return VerifiedSamlIdentity(
        subject=subject_val,
        email=email,
        name=display_name,
        raw_roles=raw_roles,
        assertion_id=assertion_id,
        not_on_or_after=cond_not_on_or_after,
    )


__all__ = [
    "ALLOWED_C14N_ALGORITHMS",
    "ALLOWED_SIGNATURE_ALGORITHMS",
    "BINDING_HTTP_POST",
    "BINDING_HTTP_REDIRECT",
    "DEFAULT_NAMEID_FORMAT",
    "ParsedIdpMetadata",
    "SamlAuthError",
    "SamlAuthnRequestResult",
    "VerifiedSamlIdentity",
    "build_authn_request",
    "build_sp_metadata_xml",
    "extract_in_response_to",
    "load_active_certificates",
    "parse_idp_metadata_xml",
    "sign_saml_xml",
    "validate_pem_certificates",
    "verify_saml_response",
]
