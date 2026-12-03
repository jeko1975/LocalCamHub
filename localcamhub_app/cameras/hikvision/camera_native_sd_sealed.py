# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Repeat final A/V proof on one write-denied object and bind its hash/size."""
from dataclasses import dataclass
from localcamhub_app.cameras.hikvision.camera_native_sd_publication import ReadSeal
from localcamhub_app.cameras.hikvision.camera_native_sd_streams import read_schema,fingerprints,compare_preservation,StreamPreservationError

@dataclass(frozen=True)
class InitialProof:
    identity:tuple
    sha256:str
    bytes_written:int

def validate_initial(path,binary,duration,raw_schema,raw_hashes,*,deadline,stop,check):
    with ReadSeal(path) as seal:
        schema=read_schema(binary,path,deadline=deadline,stop=stop,check=check)
        hashes=fingerprints(binary,path,duration,deadline=deadline,stop=stop,check=check)
        compare_preservation(raw_schema,raw_hashes,schema,hashes)
        return InitialProof(seal.identity,seal.sha256(check),seal.size())

def seal_prepared(path,binary,duration,raw_schema,raw_hashes,proof,expected_bytes,*,deadline,stop,check,_seal_type=None):
    seal=None;lease=None;owned=False
    try:
        seal=(_seal_type or ReadSeal)(path)
        if seal.identity!=proof.identity:raise StreamPreservationError('Prepared file identity changed; replacement preserved.')
        owned=True
        if seal.size()!=proof.bytes_written or seal.size()!=expected_bytes:raise StreamPreservationError('Prepared byte count changed after validation.')
        schema=read_schema(binary,path,deadline=deadline,stop=stop,check=check)
        hashes=fingerprints(binary,path,duration,deadline=deadline,stop=stop,check=check)
        compare_preservation(raw_schema,raw_hashes,schema,hashes)
        digest=seal.sha256(check)
        if digest!=proof.sha256:raise StreamPreservationError('Prepared bytes changed after initial validation.')
        lease=seal.upgrade()
        if lease.identity!=proof.identity or not lease.matches(path):raise StreamPreservationError('Prepared object was replaced during upgrade.')
        # Continuous no-write anchor; recheck same-object bytes after upgrade.
        if lease.size()!=expected_bytes or lease.sha256(check)!=digest:raise StreamPreservationError('Sealed object changed during upgrade.')
        result=lease;lease=None
        return result,digest,expected_bytes
    except BaseException:
        if lease is not None:
            try:lease.discard()
            finally:lease.close()
        elif seal is not None and seal.handle is not None and owned:
            cleanup=seal.upgrade()
            try:cleanup.discard()
            finally:cleanup.close()
        raise
    finally:
        if seal is not None:seal.close()
