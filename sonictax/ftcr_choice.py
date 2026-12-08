# Copyright (C) 2026 TheBlueSonic-Coder
# SPDX-License-Identifier: GPL-3.0-only

"""Export-only FTCR choice using the existing claim record and local JSON pattern."""
import hashlib
import json
import os
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from types import SimpleNamespace

from cgt_db.annual_income import FtcrClaimDecision, FTCR_APPROVED, _claim
from cgt_db.annual_liability import (LEGACY_UK_INTEREST, PERSONAL_AMOUNTS, TAXED_UK_INTEREST,
                                    missing_personal_amounts, outside_uk_interest)
from cgt_db.hs263 import Hs263Row, Hs263Schedule
from cgt_db.pension_relief import PENSION_AMOUNT, PENSION_CONFIRMED, RELEVANT_EARNINGS
from cgt_matching.runner import _object, _no_number
from annual_policy_resolution import resolve_annual_policies

APPLICATION = 'Use the application’s calculated eligible FTCR'
ONLINE = 'Let HMRC calculate FTCR online'
CHOICES = (APPLICATION, ONLINE)
FIELDS = {'format_version','tax_year_start','fx_method','calculation_view',
    'claimed_amount_gbp','reviewed','decision_reference','input_sha256',
    'decisions_sha256','approved_total_liability_gbp'}


def _exact(value):
    if isinstance(value, Decimal):
        return {'decimal':str(value)}
    if isinstance(value, date):
        return {'date':value.isoformat()}
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, SimpleNamespace):
        return vars(value)
    raise TypeError('Unsupported calculation fact for FTCR binding')


def _hash(value):
    return hashlib.sha256(json.dumps(value,default=_exact,sort_keys=True,
        separators=(',',':'),ensure_ascii=True).encode('utf8')).hexdigest()


# This release only can recognise the previous package manifest after the
# annual policy extraction. Any other code or bundled-resource change retains
# the existing requirement to reconfirm the saved choice. Include Git for
# Windows line-ending variants of the same audited source and resources.
_POLICY_EXTRACTION_MANIFESTS = frozenset({
    '1b1c6cc6063853883d4a372f6f8aa538a3944f35d8ec354d9f565dca45c0b27e',
    '7e5447db16831e70419cff0bacd68ec3ecd00d1c191c6fe51f2c20badddf1eb2',
    '8b2a3fcadadafa1e36d357d7ec0074066af87f4fb41177015fa20f69290f0105',
    '9653df4b91a08226cdd30f749a5163ddad15126208504516259d7c297e26e8b7',
    'cd5c917a5ede29499201019b1d8437deb316daab09bcbd1af6b218faad55975f',
})
_POLICY_EXTRACTION_ADDED = (
    'cgt_matching/annual_policies/liability-2024.json',
    'cgt_matching/annual_policies/liability-2025.json',
    'cgt_matching/annual_policies/reporting-2024.json',
    'cgt_matching/annual_policies/reporting-2025.json',
    'cgt_matching/annual_policy_data.py',
    'cgt_matching/annual_return_policy.py',
)
_POLICY_EXTRACTION_REPLACED = {
    'cgt_db/tax_policy.py': 'ede8ceba3adb923b3f0948eefd63d05ea89964ee00146dc3368ae63861239f09',
    'cgt_db/tax_policy_store.py': '5154ca7e219c2392a26860abd7a73e9d3044a0a79030d03f00f270cc54ffcd99',
    'cgt_matching/annual_runner.py': 'aad2fdfbe29a26c017961f33d0cceec60d12a64d85562dd78fccf858c1076b55',
    'cgt_matching/sa108_reporting.py': 'd1c5275cf6dfdb7d51343c55faedd0782dd2ec5615e84338d613d17ff30f8a34',
    'cgt_matching/treasury_bills.py': 'd27e9e4bff4f800034c31d671ef9fee52347f996ce75b51c8f749bd20d11667e',
}


# Audited TAX-POLICY-3 transitions from 9dc77ad, including Git for Windows
# checkout variants. The prior map is reconstructed only for these exact
# calculation-code manifests. All policy, facts and approval checks still apply.
_RESOLUTION_RELEASES = (
    (frozenset({
        '5761d6053bf2f0ddaab72aed61b7f1595d83c4916b870cf7bbd385bdc49291a4',
        '604c95653b47cfbda1d5dfe1b7ce779a58ee49c991816afe480ab2a5fa1aea13',
        '698ffe6653e9c5dcb48c5433d08fed5c13ef56a1e6182adff09a6e85ff04a423',
        'f74ef34d5c424763762eec33561820a35978b1c7f653710d3042e7ea0cf1150c',
    }), {
        'cgt_db/annual_liability.py': 'ba9fb7f8e30cbccd2e506361af21525432d314e0b34a94a46b3bfeb827eea084',
        'cgt_db/tax_policy.py': '53d3ae0d01418fc12c3f907c001c38cb36dc8c8d186fd2b2fe930270056742d8',
        'cgt_db/tax_policy_store.py': '82313289cfa3b698c764ef263ca11ab0d26720cc30e850711c8678ed785ca78f',
        'cgt_matching/annual_coordinator.py': '7b821a6375b3283f1d510279f0803f41716345b9bba0798925aa76aec909422b',
        'cgt_matching/annual_policies/liability-2024.json': '3b476156c4f952ec44ae4ac84abe8874f790f1f512ec01c6dc6fe4a58ade82c2',
        'cgt_matching/annual_policies/liability-2025.json': '1bf862f42555520b8a96561b5c1bbda24e0862aa76bfc784b92cd91635e6254c',
        'cgt_matching/annual_policies/reporting-2024.json': 'a8e4505d54b3a8f7c5a21bf27b9fd73b289624267c17f38d0fd2a0608cae43fa',
        'cgt_matching/annual_policies/reporting-2025.json': 'beb4fa3680bd77ad480ef6f677d04ebb9cdcb442011876249fa64a9bd05408a6',
        'cgt_matching/annual_policy_data.py': 'c300ec083182288be1edb4b81b4ad810de80b4b6d0abb4bb4c51f10095103949',
        'cgt_matching/annual_reporting.py': '8fc8fe8b48239140e546109e9414ac36d9144f549d4d25f7d2ac7f87065e58ca',
        'cgt_matching/annual_return_policy.py': '8bc0cff2083d3dbddabe825e75a6e965612ff25524bf8f4b4fadcda61fa0b541',
        'cgt_matching/annual_runner.py': '4bd0fc4a69854b5cd5d392e45f0b7fdd85533d175936d913488b4f06c35c23c3',
        'cgt_matching/application_options.py': 'c63e98850d0b1deb643f55c26fe8d4c7963681a058dddf77af0f7a23067ce302',
        'cgt_matching/application_shares.py': 'b01f49eae406db8dca1d1b7bf78bce7e8eca9f61440e04f784343f8f388f924c',
        'cgt_matching/option_aggregation.py': 'c52837331fdc63b806a6a8c314014f9c22f8dd049a5fad70a208719ea982c0f8',
        'cgt_matching/option_reporting.py': 'c20970b179c4dc52bae487308438201cd0f9569b2c160c64e9b9c446699f88b4',
        'cgt_matching/sa108_reporting.py': 'b695f6ed7a7ec2be9376b11b1f9391281ed565139243a285d36c9ff0c2fc3d75',
        'cgt_matching/share_aggregation.py': '42ee61e0e217f541e654b7efec41318b4aff2235467918426ab3e225d4692db1',
        'cgt_matching/share_reporting.py': '01eaa29681c4cef0bfa841e1089e4679d6bba5f6376a8a4e71855c9b2514e406',
    }),
    (frozenset({
        'a1e7391441830f6c063020306d8bd31ae65e2df39ac95dfecab899e88180b349',
    }), {
        'cgt_db/annual_liability.py': 'ba9fb7f8e30cbccd2e506361af21525432d314e0b34a94a46b3bfeb827eea084',
        'cgt_db/tax_policy.py': '53d3ae0d01418fc12c3f907c001c38cb36dc8c8d186fd2b2fe930270056742d8',
        'cgt_db/tax_policy_store.py': '82313289cfa3b698c764ef263ca11ab0d26720cc30e850711c8678ed785ca78f',
        'cgt_matching/annual_coordinator.py': '7b821a6375b3283f1d510279f0803f41716345b9bba0798925aa76aec909422b',
        'cgt_matching/annual_policies/liability-2024.json': '3b476156c4f952ec44ae4ac84abe8874f790f1f512ec01c6dc6fe4a58ade82c2',
        'cgt_matching/annual_policies/liability-2025.json': '1bf862f42555520b8a96561b5c1bbda24e0862aa76bfc784b92cd91635e6254c',
        'cgt_matching/annual_policies/reporting-2024.json': 'a8e4505d54b3a8f7c5a21bf27b9fd73b289624267c17f38d0fd2a0608cae43fa',
        'cgt_matching/annual_policies/reporting-2025.json': 'beb4fa3680bd77ad480ef6f677d04ebb9cdcb442011876249fa64a9bd05408a6',
        'cgt_matching/annual_policy_data.py': '235b736435a09f63b8869cb33c897ab7dca521da7ba3842eb9f0fb46afbc9b3f',
        'cgt_matching/annual_reporting.py': '8fc8fe8b48239140e546109e9414ac36d9144f549d4d25f7d2ac7f87065e58ca',
        'cgt_matching/annual_return_policy.py': '00d644c445690804123e5c283ce8e43fbaf5f048311ef9d0cad2dd5a64815c21',
        'cgt_matching/annual_runner.py': '4bd0fc4a69854b5cd5d392e45f0b7fdd85533d175936d913488b4f06c35c23c3',
        'cgt_matching/application_options.py': 'c63e98850d0b1deb643f55c26fe8d4c7963681a058dddf77af0f7a23067ce302',
        'cgt_matching/application_shares.py': 'b01f49eae406db8dca1d1b7bf78bce7e8eca9f61440e04f784343f8f388f924c',
        'cgt_matching/option_aggregation.py': 'c52837331fdc63b806a6a8c314014f9c22f8dd049a5fad70a208719ea982c0f8',
        'cgt_matching/option_reporting.py': 'c20970b179c4dc52bae487308438201cd0f9569b2c160c64e9b9c446699f88b4',
        'cgt_matching/sa108_reporting.py': 'b695f6ed7a7ec2be9376b11b1f9391281ed565139243a285d36c9ff0c2fc3d75',
        'cgt_matching/share_aggregation.py': '42ee61e0e217f541e654b7efec41318b4aff2235467918426ab3e225d4692db1',
        'cgt_matching/share_reporting.py': '01eaa29681c4cef0bfa841e1089e4679d6bba5f6376a8a4e71855c9b2514e406',
    }),
)


# TAX-POLICY-5 adds the option to disclose unmapped lending only in the return
# projection. These exact release manifests retain the prior investment identity.
_UNMAPPED_LENDING_RELEASES = {
    'a967230313c92cfe2ceacde8bc9366ba784b57392cca67e30d41fa3f61954664':
        'fe1ee7416dcebd574f72ff91b0c66e71655890e35e90349c390501b57830b636',
    'e682ecfed8281a892e2a9ab12f36b2f7d77e7d72a1fd0312c7bef372fbb7c851':
        'fe1ee7416dcebd574f72ff91b0c66e71655890e35e90349c390501b57830b636',
    'b2fdb2ca2d12e16f429f07adb01c94c466a4cd65ef0489f4c76b5b74c10d180c':
        '64346bf7c0acfa0e2c6a986bbf425ea5cc1022bf4f0215d25e4fc930f9109eeb',
}

# The policy workflow changes only validation of optional local evidence.
# Reconstruct the exact predecessor for audited source, deliverable and Git line endings.
_OPTIONAL_EVIDENCE_RELEASES = (
    (frozenset({'4472bbd29beae9fd731b149177b783f5970fc312c4e4c1a23674185870a3336f',
                '83ff83e36dea88f362c8e26d16c0519fea669f530cc7dd1b529bd640fbf4beef'}), {
        'cgt_db/tax_policy.py': 'd66c3a9810d0cebc00c6b628cd7677585fb57e5ab5491b3f6c0c2e8713c7f1fb',
        'cgt_matching/annual_policy_data.py': 'a0abb06d3909099e2878fb56578cd6ffbe0a9cee76e9d870a8269a2e24c4b4e0',
        'cgt_matching/annual_return_policy.py': '7a122213bcab4cdfa3b75d9fb9d63d3b98117496dda3dc2b5e99a39c5e3e1496',
        'cgt_matching/sa108_reporting.py': '2e864a96628319efe4484ef3d6a2e10c978a8903a0ffe274be547c16bced474b',
    }),
    (frozenset({'b6d7f1d0c544d9ddd1f6aeb30981a803858516e658638fcd01eae9fec6076e42'}), {
        'cgt_db/tax_policy.py': 'dc1502ba0fbe4451b67feef6f1bd96cbf622aa073f7b800a4a3c20d693ea19b7',
        'cgt_matching/annual_policy_data.py': 'f2c073f08bac97156f53fce8d681a2637cc0921bc0ed4b74ead2a416c77de952',
        'cgt_matching/annual_return_policy.py': '7a122213bcab4cdfa3b75d9fb9d63d3b98117496dda3dc2b5e99a39c5e3e1496',
        'cgt_matching/sa108_reporting.py': '5090d1d0328a8a196dd5c43a1953c4fda51ecc837d5e8ca342cdeabbcbeecb5e',
    }),
    (frozenset({'32f4954f56cd79efc10421c2008631bc029259d020763bbbb4894df8e15b8406'}), {
        'cgt_db/tax_policy.py': 'd66c3a9810d0cebc00c6b628cd7677585fb57e5ab5491b3f6c0c2e8713c7f1fb',
        'cgt_matching/annual_policy_data.py': '8106210439b8b8cd23db1589f659d5300fdab1aca059217f264748aa274a9168',
        'cgt_matching/annual_return_policy.py': '6b1ada274afd090f96e6f60fc661c1fe01fcf0820587b1387ddfdeab6f32d1b3',
        'cgt_matching/sa108_reporting.py': '2e864a96628319efe4484ef3d6a2e10c978a8903a0ffe274be547c16bced474b',
    }),
)


# Bind old claims across these audited policy-only and line-ending changes.
# All other source hashes and inputs must still match the saved claim.
_POLICY_SIMPLIFICATION = {
    'cgt_db/tax_policy.py': (
        (
            '151eae8357a248de1b836e899adffc5714843b096f2bc932c9c4a932adc2be58',
            '2fcf9533ece2911840a2c160be2197c06a5dfca3f84527e6b4fc6993f67642c1',
        ),
        (
            '511e277060f23613cd257333da5d94eaf0bd9305b84764d6400800d03a7bc0b1',
            '8cb37957a84d3cf0371e88f499425b1db197c662e40932d66ffda00d2ec50605',
            '8cb37957a84d3cf0371e88f499425b1db197c662e40932d66ffda00d2ec50605',
        ),
    ),
    'cgt_db/tax_policy_store.py': (
        (
            '37a39f924301f01911b2b771e19c9a7df51b911b372505e895f43a1b27e71493',
            '6073d5f825e94dfbc70197063c85c2a1bf27c5a47d7bb9a876a8404a7686a760',
            'ddd2578eec2ca930f44f766c87ccd412ce6d9be914a1405e95cd0f07de77634f',
        ),
        (
            '6072bc4cc36e926395afcba137db0284653fc179e6274e5ea91fbdf9d8f88199',
            '91d916c54ae95f47ffef0a981c6a420be57d2cd9a6c9eed1ccf44d67c743ff9d',
            '91d916c54ae95f47ffef0a981c6a420be57d2cd9a6c9eed1ccf44d67c743ff9d',
        ),
    ),
    'cgt_matching/annual_policy_data.py': (
        (
            '24b926ce8f22d420be0fee4dc690d3d0e01fdadd4248e97b34a473877a170eaf',
            '7762c26d268ca7c0e30de51ad0600c3493cfaa2d181ad4221418f271614fb16f',
            'ade381440278d84b864abcbae32f23faf4b923ebfab133f3371f22da80d1de61',
        ),
        (
            '22e5fa27ddaa81298724c885973d36e1a714fa6ea03ce5e0318e0cae0bc231a8',
            '4c2f2d6798edbdef088a19bd4078559419d21495ba1540e160d061680af8cf1e',
            'e143c43933a89f29165a6112eb4067edf5e47a86642f9fe143b92d47eb89c750',
        ),
    ),
    'cgt_matching/annual_return_policy.py': (
        (
            '71353b16564e655ae9dc497e9f0bbfeca81b07885e86908ee5fc9fa69b3af1c3',
            '8b9409f3b68d1e0fca0444a477cdf15d0b07378afa3112dfe13eebc0c78bc8f8',
        ),
        (
            'd95fd3017ca3efaac4a1304091e34f85909b0ebcdd59f60ce3beb62b0e93ec98',
            'd95fd3017ca3efaac4a1304091e34f85909b0ebcdd59f60ce3beb62b0e93ec98',
            '5ff6ac943f262cb6cc0f459cb0cd5c560f7e4f9c29481364f6d566e7478f6c12',
        ),
    ),
    'cgt_matching/annual_runner.py': (
        (
            '57883cd4bc2bbe2df3109678175ed2a3820cfe73755ffceffe591a37a578cfcc',
            'd9f4d96640bbedb30f1a9e94417d47a26ee6c5b8fd8792764ff8b65ad31df05d',
        ),
        (
            '7470ca0826f7110b7023645064538d8f04ad0d0c9c1849747d8971c79ff2ff75',
            'd2b23d097f34d049f05c9f64844da970634f7f5ea06356f25b7e92cc67b4d9a3',
            'd2b23d097f34d049f05c9f64844da970634f7f5ea06356f25b7e92cc67b4d9a3',
        ),
    ),
    'cgt_matching/calculation_reuse.py': (
        (
            '95177ddc689b274a8cc2632a5efb83c3c1cf7519f0b8c46f183563b5b13d6a48',
            'ec51d52bf8886616b7242bf8cae65ce9e0b7e8fee7f940177f4cc5fa2a15f80b',
        ),
        (
            '95177ddc689b274a8cc2632a5efb83c3c1cf7519f0b8c46f183563b5b13d6a48',
            '95177ddc689b274a8cc2632a5efb83c3c1cf7519f0b8c46f183563b5b13d6a48',
            'ec51d52bf8886616b7242bf8cae65ce9e0b7e8fee7f940177f4cc5fa2a15f80b',
        ),
    ),
    'cgt_matching/ordinary_lapse_evidence.py': (
        (
            '3a7ad99d0120cb59e4df60f8f38e3ef8f1c08d5a8d5831c3b928f13dba6d6da5',
            '6505432763bb89694ebf1968b271d027be6d4f5406a6f4b490ebd39cef11e5fd',
        ),
        (
            '6505432763bb89694ebf1968b271d027be6d4f5406a6f4b490ebd39cef11e5fd',
            '6505432763bb89694ebf1968b271d027be6d4f5406a6f4b490ebd39cef11e5fd',
            '3a7ad99d0120cb59e4df60f8f38e3ef8f1c08d5a8d5831c3b928f13dba6d6da5',
        ),
    ),
    'cgt_matching/partial_shares.py': (
        (
            '0e9b9a59790c650a703a479457887461df3ac525da958e53892bc1fb206d8a19',
            'e78e1c65cb836310aad549f3131ce6223353793e987ae4f758c602285fae6823',
        ),
        (
            '0e9b9a59790c650a703a479457887461df3ac525da958e53892bc1fb206d8a19',
            '0e9b9a59790c650a703a479457887461df3ac525da958e53892bc1fb206d8a19',
            'e78e1c65cb836310aad549f3131ce6223353793e987ae4f758c602285fae6823',
        ),
    ),
    'cgt_matching/rights_lifecycle.py': (
        (
            '1616e25e50de4cca65a15f7f5fa1b1c3c01c12638a6bae372be124b529f3103b',
            'ca41b12c8d47d71facaeaa59ac1f566131948533d0539b851443b7b406d9fa23',
        ),
        (
            'ca41b12c8d47d71facaeaa59ac1f566131948533d0539b851443b7b406d9fa23',
            'ca41b12c8d47d71facaeaa59ac1f566131948533d0539b851443b7b406d9fa23',
            '1616e25e50de4cca65a15f7f5fa1b1c3c01c12638a6bae372be124b529f3103b',
        ),
    ),
    'cgt_matching/rights_treatment.py': (
        (
            '597aa90055663ec8e762c8f7c3b997779b9bdbd88c3d9e7b61599c9ae14b89a6',
            'f9c04a71ff2ff7483b2d15b77f5f92cb25f5b30b016edbe9c470835a3834c021',
        ),
        (
            '597aa90055663ec8e762c8f7c3b997779b9bdbd88c3d9e7b61599c9ae14b89a6',
            '597aa90055663ec8e762c8f7c3b997779b9bdbd88c3d9e7b61599c9ae14b89a6',
            'f9c04a71ff2ff7483b2d15b77f5f92cb25f5b30b016edbe9c470835a3834c021',
        ),
    ),
    'cgt_matching/sa108_reporting.py': (
        (
            '1070c24355ec7ee16c200fc950cc32bbf055fa0b07cac518032f18642d1b41d3',
            'c60a0678d6f99b151cbbe6f8a3e17b78372e7041d82dac86c55b7bf5d33be1be',
        ),
        (
            'a97b94f40d2656e64adaf7fca2f61396076c2b96f49b3d520d3057f656a7177c',
            '31100fc4b5ebc0eff4f098d45ad37027f7a265d63f5255e9f29423ec840e06ed',
            '31100fc4b5ebc0eff4f098d45ad37027f7a265d63f5255e9f29423ec840e06ed',
        ),
    ),
}


def _policy_simplification_predecessors(code_hashes):
    if not all(code_hashes.get(path) in current for path, (current, _) in _POLICY_SIMPLIFICATION.items()):
        return []
    prior_versions = zip(*(previous for _, previous in _POLICY_SIMPLIFICATION.values()), strict=True)
    return [code_hashes | dict(zip(_POLICY_SIMPLIFICATION, prior, strict=True)) for prior in prior_versions]


def _investment_binding(result, code_hashes):
    facts = (result.tax_year_start, result.fx_method, result.database_sha256, code_hashes,
             result.shares, result.purchased_options, result.written_options,
             result.offshore_income_gains, result.investment_income)
    return _hash(facts)


# UK interest split from 799ce35. Preserve an old choice only when all
# other calculation code, facts, personal amounts, policy and liability match.
# Include the committed and Windows checkout line endings of the audited files.
_UK_INTEREST_PREDECESSORS = {
    'cgt_db/annual_liability.py': {
        '24da5031cdf4c0413f67f2e49c62f1cde61bfda3ac61caeb8e9fd54f2939f449':
            '0480d2adb6e653ad6ab2039b97b8e980d5104bb65a7abfc8dd1001da20431b12',
        '898156d388cc22ec9dc01380a9fb72aedf694613f776f275f6061e359ef3de9f':
            'e9cde129a8a8ef06cdf79ff19a5b7a7ce0b5fb7fc969ac7fd3511327f6366018',
    },
    'cgt_db/tax_policy.py': {
        '0186f46bf7bd866267ad6b68cdb3faceaf14c47fa8f3d8124be1bb03abeac9ab':
            '2fcf9533ece2911840a2c160be2197c06a5dfca3f84527e6b4fc6993f67642c1',
        '74cb723eb0ded42540f1530ec0e654b759805d4764e4806c744e8661196db5cc':
            '151eae8357a248de1b836e899adffc5714843b096f2bc932c9c4a932adc2be58',
    },
    'cgt_matching/annual_return_policy.py': {
        '27792f79c662252b4463caf5f7f523980c50a2dda816c5190500ec4586ed3f72':
            '9f25b2bbc9cba57067b8d6552127267a10f8a9c6ff088d359e4d4b8eaa6126e8',
        'b3e09a4b367f91e15d3efbe54bb1492bc20589d9142d965b8891ff7a83b8ef89':
            '3eee743dccd57adc9767a458c478a2dfd31c043d6a828b3de58ec187e40dd7d1',
    },
}


# The Gift Aid assessment is absent from nil-donation liability. Recognise
# only the reviewed code transition from 9cfec5f (LF and CRLF).
_GIFT_AID_PREDECESSORS = {
    '0030db07f199e6ebac62730e10a48e2fa9a573362a0d8fbe7d982ccddf0a7877':
        '24da5031cdf4c0413f67f2e49c62f1cde61bfda3ac61caeb8e9fd54f2939f449',
    'c969097657e5861a4b3a9f51aaf84c63d8492a772d5d79967cfa2f0fff7ffa8f':
        '898156d388cc22ec9dc01380a9fb72aedf694613f776f275f6061e359ef3de9f',
}


# Reviewed transition from 1f92217, for Git's LF and CRLF checkouts. The
# unchanged personal, liability, policy and investment facts must also match.
_PENSION_RELIEF_PREDECESSORS = {
    'cgt_db/annual_liability.py': {
        '2c20073c114cdcb22d5e4311f951c9991d93483aa4d94705b5a41b5153862fc0':
            '0030db07f199e6ebac62730e10a48e2fa9a573362a0d8fbe7d982ccddf0a7877',
        '3b7ea360d9f86fb7109d0bc450bbf8e0048c82b32e830dca7bf6020fa55d57c0':
            'c969097657e5861a4b3a9f51aaf84c63d8492a772d5d79967cfa2f0fff7ffa8f',
    },
    'cgt_db/personal_inputs.py': {
        '1e33635561da236e9486954b6b91140813e0324ed3f2eaf68e5efa28aa869c0e':
            'ad1fb6046ff18972a9692e5e860280c75efeced8b02a4392339ce820582f4119',
        'db7794e837deb09d0c131ba9206a0b538957f615feea55254d1bc779cccf06f6':
            '231e181a2099097cd8ba1533d4cd0473ab9e698a65efc92cfcc5ae02f74d8e6d',
    },
    'cgt_db/pension_relief.py': {
        '14448ccd35b9cf756f26fe14bb4c58fc362c0e9961e85d600857af4cc6e5d545': None,
        'a1727f2935862bbaff455ef9161fe742319f31f29db9dd9f0b5f3f5bfa08149d': None,
    },
}


# Annual policy catalogue and printed SA108 page changes from 055922a.
# Only these audited LF/CRLF source transitions can be substituted. The
# stored liability, effective policy, evidence and eligibility still have to match.
_ANNUAL_CATALOGUE_PREDECESSORS = {
    'cgt_db/tax_policy_store.py': {
        'f7138627254b146c1ab0e1562e10559ec27834201ab70e71ad6308131b259e71':
            'ddd2578eec2ca930f44f766c87ccd412ce6d9be914a1405e95cd0f07de77634f',
        'd82d17aeeee257984e5246eac0ef23bdd0a28f4823bf126df479e135a7fae7e1':
            '6073d5f825e94dfbc70197063c85c2a1bf27c5a47d7bb9a876a8404a7686a760',
    },
    'cgt_matching/annual_policy_data.py': {
        '9d478a7b37c6758a54c693538516a61295e2ad345c707bbc1e22a870c64c05c4':
            'ade381440278d84b864abcbae32f23faf4b923ebfab133f3371f22da80d1de61',
        '951d76f7344b3df1e3a1a2b58caa1697437a2dad585eea7dbcddb3e124cf0e68':
            '24b926ce8f22d420be0fee4dc690d3d0e01fdadd4248e97b34a473877a170eaf',
    },
    'cgt_matching/annual_return_policy.py': {
        '6e41d45d6f84ef1641a76dac41b7fa76179888f915b1c1ab864a39944ad6d8af':
            '27792f79c662252b4463caf5f7f523980c50a2dda816c5190500ec4586ed3f72',
        '0415b961f1874909ba637b3f11070bbfe3d91ecee904bf3efa6c5c66cd837ebc':
            'b3e09a4b367f91e15d3efbe54bb1492bc20589d9142d965b8891ff7a83b8ef89',
    },
}


# Annual policy discovery, reporting and model guards audited against 2926bae.
_ANNUAL_MAINTENANCE_PREDECESSORS = {
    'cgt_db/annual_liability.py': {
        '69b9e0649057da8bf2942786728ab58d4bf55cada281cd5c43f507ddc504c5a5':
            '2c20073c114cdcb22d5e4311f951c9991d93483aa4d94705b5a41b5153862fc0',
        '93f08f7d30622fff5b17d52ea5d82d6e70e1584de042f709ebd1f606920de4fe':
            '3b7ea360d9f86fb7109d0bc450bbf8e0048c82b32e830dca7bf6020fa55d57c0',
    },
    'cgt_db/income_tax_baseline.py': {
        '6cd74d7f69377c5a205a09249b25efcc2679b26f012b09e1a48ab5fcc92eadab':
            '31d1a322fbd8a2a2b591a6d8718c3bff036dbbcaeb9da41584a9342ec78ab135',
        '4c6c4819ef2de34e093bbba340aee6597b1d9ca625d3970683c6ffa42a05b997':
            '0b5b2b11436e5fc8d1b57dee0e250f97a1a931f189b190cef2803eff728f6bfb',
    },
    'cgt_db/tax_policy.py': {
        '23729da30d86f3a27e922f75554f7f301e15347d7ec7e7f8e7e99992bfbd58aa':
            '0186f46bf7bd866267ad6b68cdb3faceaf14c47fa8f3d8124be1bb03abeac9ab',
        '99e6517ebabca0ece2508735239a3f62f87d0fe5e94254b1446d97ee92c8d0a8':
            '74cb723eb0ded42540f1530ec0e654b759805d4764e4806c744e8661196db5cc',
    },
    'cgt_db/tax_policy_store.py': {
        'c9601409f4c0fa2e34984e87aebc8ff19940553319e45c4ea551ee4e474cbe85':
            'f7138627254b146c1ab0e1562e10559ec27834201ab70e71ad6308131b259e71',
        '3619e481aa91b0e907827c2951af36f73b0b44e7fbd3b31a71ace9da616ccc9f':
            'd82d17aeeee257984e5246eac0ef23bdd0a28f4823bf126df479e135a7fae7e1',
    },
    'cgt_matching/annual_policy_data.py': {
        'fab8a8db8f56e825b629eaa4646cbd947e9bb0ef33ea2f7494bdf995a0396d0f':
            '9d478a7b37c6758a54c693538516a61295e2ad345c707bbc1e22a870c64c05c4',
        '84f1ace7b998c747d27a348659d178739bf74f67392b96f4409d9883bb5a233c':
            '951d76f7344b3df1e3a1a2b58caa1697437a2dad585eea7dbcddb3e124cf0e68',
    },
    'cgt_matching/annual_return_policy.py': {
        '737627ec7b79f68ea935e361b199148d4ba1f517206fc8447631e6ffae6e4645':
            '6e41d45d6f84ef1641a76dac41b7fa76179888f915b1c1ab864a39944ad6d8af',
        '736f1b8462a2f39d6491b383fec8da06dfd66fd1da1424c23a70ee46c0d4ce54':
            '0415b961f1874909ba637b3f11070bbfe3d91ecee904bf3efa6c5c66cd837ebc',
    },
    'cgt_matching/annual_runner.py': {
        '9edccbab14355d52525da598b9cb1b47b0e615c7e9fbac33d9a69a689a775482':
            'f5d015249ee91122a9c33282c11d15b229fd34e6575b2cd7e1c719e0ff18f27f',
        '1d6402fe578564905982b31a110753c7dbf7f79271c43b847816b6f2618d4165':
            '90af0c912018e11cddeef44f299ff0fe070d0335748dee92f5a62d6c4afc9d59',
    },
    'cgt_matching/sa108_reporting.py': {
        'e81ffb745898b06c4dd7fe4a0e95902912865741aa6bd9797cecf31eac645a71':
            'c60a0678d6f99b151cbbe6f8a3e17b78372e7041d82dac86c55b7bf5d33be1be',
        '34da810e7f6f3ee7b47fc0929e1dc070312ede4f16fbcf63b15123e088818bd6':
            '1070c24355ec7ee16c200fc950cc32bbf055fa0b07cac518032f18642d1b41d3',
    },
}


def _previous_code_manifests(code_hashes):
    candidates = []
    if all(code_hashes.get(path) in versions for path, versions in _ANNUAL_MAINTENANCE_PREDECESSORS.items()):
        candidates.append(code_hashes | {path: versions[code_hashes[path]]
                                         for path, versions in _ANNUAL_MAINTENANCE_PREDECESSORS.items()})
    for candidate in (code_hashes, *candidates):
        if all(candidate.get(path) in versions for path, versions in _ANNUAL_CATALOGUE_PREDECESSORS.items()):
            candidates.append(candidate | {path: versions[candidate[path]]
                                           for path, versions in _ANNUAL_CATALOGUE_PREDECESSORS.items()})
    for candidate in (code_hashes, *candidates):
        if all(candidate.get(path) in versions for path, versions in _PENSION_RELIEF_PREDECESSORS.items()):
            previous = {path: _PENSION_RELIEF_PREDECESSORS.get(path, {}).get(digest, digest)
                        for path, digest in candidate.items()}
            candidates.append({path: digest for path, digest in previous.items() if digest is not None})
    path = 'cgt_db/annual_liability.py'
    for candidate in (code_hashes, *candidates):
        candidates.extend(_policy_simplification_predecessors(candidate))
        before_gift_aid = _GIFT_AID_PREDECESSORS.get(candidate.get(path))
        if before_gift_aid:
            candidates.append(candidate | {path: before_gift_aid})
    for candidate in (code_hashes, *candidates):
        if all(candidate.get(path) in versions for path, versions in _UK_INTEREST_PREDECESSORS.items()):
            previous = candidate | {path: versions[candidate[path]]
                                    for path, versions in _UK_INTEREST_PREDECESSORS.items()}
            candidates.extend((previous, *_policy_simplification_predecessors(previous)))
    for candidate in (code_hashes, *candidates):
        candidates.extend(candidate | prior for manifests, prior in _OPTIONAL_EVIDENCE_RELEASES
                          if _hash(candidate) in manifests)
    for candidate in (code_hashes, *candidates):
        previous = _UNMAPPED_LENDING_RELEASES.get(_hash(candidate))
        if previous:
            candidates.append(candidate | {'cgt_matching/annual_return_policy.py': previous})
    for candidate in (code_hashes, *candidates):
        candidates.extend(candidate | prior for manifests, prior in _RESOLUTION_RELEASES
                          if _hash(candidate) in manifests)
    for candidate in (code_hashes, *candidates):
        if _hash(candidate) in _POLICY_EXTRACTION_MANIFESTS:
            previous = {key: value for key, value in candidate.items() if key not in _POLICY_EXTRACTION_ADDED}
            candidates.append(previous | _POLICY_EXTRACTION_REPLACED)
    return candidates


# Exact PARTIAL-CGT-2 predecessor hashes (LF and CRLF). An existing choice
# still needs the same database, investment facts, policy, liability and eligibility.
_PROVISIONAL_OPTION_PREDECESSORS = {
    'cgt_matching/application_calculate.py': {
        '9eef26f5fc65213fcbbd094e0f06c932c8ed01f109df15f1265fbe99e5c9b831':
            '114920beb9de42b621bd912d0207cc6cb0575931edde571b33901c576f04ab81',
        'e12549ed0ef7053a59004ac25a4e6597acc5045d6767fad20409345d69c80aa2':
            '4c735eb7f8f60ce90ce37451efa2d2c6b50ad9b262f8776ea1af8a56325adb4f',
    },
    'cgt_matching/application_confirmations.py': {
        'ed1e7958a50821e12233356b33d7dd742341fe529885a1c0daf4e25db3795865':
            'd07ee51428b149bfe0e5e18fe1d85745452fc82149dd55c6f065048b221ba3bd',
        'faf5aaaa39f68b7235bf9ee19afa433d97fe7063a102f283b933bb25fbca6054':
            '25034d05229249ded2646c9ccfa8d975b269b5e7b6cf8c16dd8daddaad739fd0',
    },
    'cgt_matching/application_options.py': {
        'a67a64ce75aa7b86b24ac2608f31b213a1f3d56990d26f55b58cdab1088662be':
            'c2e350724b882f288d51784981bdb5ba9de9c27bf376bd07ef0c4cf8c4b3a097',
        '0aaf09f64ed60f9af04b879221ae4744d8a2c4f6399c32b6299b23086234bb37':
            '8128266e4ad5da9433f8c4d4e8ebd64888d61861f742d41d1ab4cc33d4da9c9c',
    },
}


# This release adds source-choice history to the profile writer. Existing
# approvals still require exact financial and evidence bindings.
_CONFIRMATION_HISTORY_PREDECESSORS = {
    'da41cdb31bab8101a5fbf8c43af68fabbee504a31a5bf442a765b0f3de82d420':
        'ed1e7958a50821e12233356b33d7dd742341fe529885a1c0daf4e25db3795865',
    '02cd45cde78fc219e6603e378f77001caca658aff68e5a05be285ac30e25d3fc':
        'faf5aaaa39f68b7235bf9ee19afa433d97fe7063a102f283b933bb25fbca6054',
}


# Source resolution changes application preparation and view adoption. A prior
# FTCR choice still requires the identical financial and evidence bindings.
_SOURCE_RESOLUTION_PREDECESSORS = {
    'cgt_matching/application_calculate.py': {
        '1bf6d42f4cfb126f8b0bad9cbc13c8fc58ee9d4e53e91beb1d94c1b647bb971d':
            '9eef26f5fc65213fcbbd094e0f06c932c8ed01f109df15f1265fbe99e5c9b831',
        '7ed7a2e87ba660ebe9a5172e8a9610934193224dcc652ccc64411164c582e87e':
            'e12549ed0ef7053a59004ac25a4e6597acc5045d6767fad20409345d69c80aa2',
    },
    'cgt_matching/application_confirmations.py': {
        'ee112e37d3cb0be4d2ab0f98ab9414c526e546a88362c4917069c63ef3a7c83f':
            'da41cdb31bab8101a5fbf8c43af68fabbee504a31a5bf442a765b0f3de82d420',
        '2be540ccb6268089068b1bb95d39d08ba0b01ad02231da718ff6b03f84cd676d':
            '02cd45cde78fc219e6603e378f77001caca658aff68e5a05be285ac30e25d3fc',
    },
    'cgt_matching/application_income.py': {
        '4571cec9ef5508f2c88cf14308d2e54ac1b035235c37818a7c6347034b4e8f46':
            '33df9eaafc975007a3e9bf49d01c57fbbbc98064d2ab489bebd45860b343bf3a',
        'a00f9d5e08651c0032ea59a29c2f1684552fd73d665029c59b0f90ff2b516400':
            '6e76b4f40436a08306fc4be52e4c8d2e62672c77228b752da9841961f6e22b9b',
    },
    'cgt_matching/application_request.py': {
        'b7b22116fe819c90bc443012c026dcd3e241e84b5fc8eb0b1e488ff07e75db83':
            '25abf106ebc2a164aea56bca81121abd1157b27164c6fe4922db9ab3b8b05022',
        'e324c5cd361787d01e0c2ee28e575ef153ff54241f149c2e59ec76d85ca5e864':
            'd9161d2a00693ca231b5e03298dcaf759423a7dc9bdc5d92a06d257f52732895',
    },
    'cgt_matching/capital_event_reviews.py': {
        '533d39d43df40acfe164f8f3b0a55a5f2ea62536302574665010e23869372b8e':
            'ccae752dda5dd240eedb83a7fa95301be2035f62e1346a84d3a2d4fd6d4b1478',
        '8dd5474b402d621d8406a704ef473efa79d8989b8247b74c073951af346f50b8':
            '5bd7371f32974b07719897b5984ec00ede5c23e21084cc9a03457a381b7ff669',
    },
    'cgt_matching/database.py': {
        '8b4127e3457afa4b18a2199d3c57b25ac41847188ec91fd9237456da6d99fbd8':
            'ce192ac12358c4a24af108a6ad632e763a1ebf542c65161935c9de4ad930f9c2',
        'b2fee88f897d206418c020d2d7bbcd3482678ee1d5a2ef64f55d85a0528e77a8':
            '55870b938f2e1792f73be3c4e1ba7d81656a85c3155742e12d00e32c8f326077',
    },
    'cgt_matching/hmrc_monthly.py': {
        '7264f2fd0b2da1f47e106a881bb4de0228546db2eb69438fb73c6441400e7391':
            '870e29d8f3a20be74e7f5f08b2d32ef0aa2559360d2ab5a016367112ab2fb019',
        'ba1a4e193eff8a1f88eed8169b95ac0d89aedc3bacd19eb8802770186794dc3c':
            '46fa9179d5f8bd5162d52033aa4324ea2728399cd156fc6c3abef2a8285fd801',
    },
    'cgt_matching/merger_reconciliation.py': {
        '829b755990da4ea2984171498942944d30e2adffb2d645912093a6f26175a26c':
            '91fcf4b8c3d2f08be8fc7611ac049f3b2786da06c8b433d50103e5a3e3925a98',
        'e062b8237f38373b3eb1ea8859680d4cff9a3578da83e709dbbb0b20c9aebf44':
            '5094e6d5153d6482c1f6f6d4a88243aeed647e87336ed4097d17c04539acff6d',
    },
    'cgt_matching/source_resolution.py': {
        'cfd2b591cf82a6c62867116c3f8b718b0635046423ef18a22707717c033e8d5f':
            None,
        '92c7ebe1bf6e732704e85c6c84128c828e675ed0663c652a6c297e3da6a881cc':
            None,
    },
}


# Exact predecessor for the capital source-evidence repair. The existing
# approval check still binds every financial fact and the same saved evidence.
_CAPITAL_EVIDENCE_PREDECESSORS = {
    'cgt_matching/application_bridges.py': {
        '993276c9b3b9564c3a9f356dd46ee50e80b3fa6a7e2944f6e23013098d6ca2a1':
            '44a39ee1828e9b29fda03479ea77519be0a7b906cdb6132204f7931099489792',
        'f4a2ff852552f45cbc2054daeffdcff9fcfb421b045f89110497bdf13e557550':
            'f5e45702914d97b78921fb0d2dac5b65c25a096bf3a1da360cddcd33acfaac4e',
    },
    'cgt_matching/application_options.py': {
        'e21fa762a96afc373716ae082a768b560812b4c550fa9836665b58c8d27663de':
            'a67a64ce75aa7b86b24ac2608f31b213a1f3d56990d26f55b58cdab1088662be',
        'c64d3963b094f3d9cccc8724a820d8287540537261736671e083e10035d0834e':
            '0aaf09f64ed60f9af04b879221ae4744d8a2c4f6399c32b6299b23086234bb37',
    },
    'cgt_matching/database.py': {
        'c0bdb668e38dcad15fa9523e3d6be7dcc7ebbc66d5d6fddfce5b3084dde1e1c2':
            '8b4127e3457afa4b18a2199d3c57b25ac41847188ec91fd9237456da6d99fbd8',
        '62d5c5a11cd3b28ebef1f4d5d6c71c95e9d2dbd3f8c2c4d6d81e96220c560e2a':
            'b2fee88f897d206418c020d2d7bbcd3482678ee1d5a2ef64f55d85a0528e77a8',
    },
    'cgt_matching/option_replay.py': {
        'fa28483c0d3d6da4ffa9f3d0390e3504404421572c0277ae85bd2623dfad230b':
            'f3eff97456526ffd086be43d93cc3f1141df80ee5437d0f91ea0db2df7c02b84',
        'b79f1feddaae0d653b4db90fdc011aefd16bf2543f5fd88ecc6e12ece917a486':
            '307fae484eef6fa8d1ee69ef4dd422ea9035df5cd1445d1dc9701c5d1db1df25',
    },
    'cgt_matching/ordinary_lapse_evidence.py': {
        '34fe245c3d746288a38db7a718780736541610d818e21f4ddf1c3b5658d2d300':
            '6505432763bb89694ebf1968b271d027be6d4f5406a6f4b490ebd39cef11e5fd',
        '9c15773a6fab7aa37d756c86998eaba26ab73b13da808f6699448aedd47bf671':
            '3a7ad99d0120cb59e4df60f8f38e3ef8f1c08d5a8d5831c3b928f13dba6d6da5',
    },
    'cgt_matching/preparation.py': {
        'd376419088c207b9771b1bc88e649104d0d59c37152210ab19603fbab38a824e':
            'a7f4b03c596172edbf686f605991c184ead50926a3b2cec621cb5cdccdd6f87b',
        '75db558c62c621e1218a0668313261fc5aafc8bcfd10887952b544e1ed6edd6c':
            '6bef11d2adc21ec6130ba750d69fe6b248dc764015034b9a71318de76fd21b50',
    },
}


# Exact code predecessor for the verified statement coverage projection.
# Historical choices still require identical financial and evidence bindings.
_STATEMENT_COVERAGE_PREDECESSORS = {
    'cgt_matching/application_calculate.py': {
        '5710b4185910a1d805e960f910489bd2587dd7bdbaf2cc6f5998444bd29c0ab9':
            '1bf6d42f4cfb126f8b0bad9cbc13c8fc58ee9d4e53e91beb1d94c1b647bb971d',
        '53f13704512d0951360ee777a16751265df8de71ce8a500e81ca0030de7f28d6':
            '7ed7a2e87ba660ebe9a5172e8a9610934193224dcc652ccc64411164c582e87e',
    },
    'cgt_matching/application_confirmations.py': {
        'e1e0ca0a26fce76727bd1f24c9eddfc21d9003afd1dcc603c9adca12c022fd16':
            'ee112e37d3cb0be4d2ab0f98ab9414c526e546a88362c4917069c63ef3a7c83f',
        'f75d21ccbff0fa76a897329cfc610f41704c27f2b23afc44d49d12e62e3ac3d1':
            '2be540ccb6268089068b1bb95d39d08ba0b01ad02231da718ff6b03f84cd676d',
    },
    'cgt_matching/application_income.py': {
        '1208ae9ec39ebff3a3a18310c2c31bbd887b2cbc7e957d2b362a354180fde8e8':
            '4571cec9ef5508f2c88cf14308d2e54ac1b035235c37818a7c6347034b4e8f46',
        '1840cb34b0b0bb7dca9471ec01c6e385c57996325db1518e6eef429db79e556c':
            'a00f9d5e08651c0032ea59a29c2f1684552fd73d665029c59b0f90ff2b516400',
    },
    'cgt_matching/application_options.py': {
        'debc8ba6700f5ce8f86d5a36280650ba9df0b97570591f99ad19b85341b6b332':
            'e21fa762a96afc373716ae082a768b560812b4c550fa9836665b58c8d27663de',
        '7decdca85abeb6c9082704005c23ce855c52efc014cf59444859066095afbd8b':
            'c64d3963b094f3d9cccc8724a820d8287540537261736671e083e10035d0834e',
    },
    'cgt_matching/application_request.py': {
        '6348bbb5f914a47947d3d9d68f93194b6bfdf3105eeebbf7b50eede477140b9d':
            'b7b22116fe819c90bc443012c026dcd3e241e84b5fc8eb0b1e488ff07e75db83',
        'a1afbf3431a55f4c50e44019b85fa007e1367d04bf0f83361ff42e3e798d1498':
            'e324c5cd361787d01e0c2ee28e575ef153ff54241f149c2e59ec76d85ca5e864',
    },
    'cgt_matching/reporting_reuse.py': {
        'ce92edb89751dc099526c4510b284107777d795877a7325b6ee960acf921ba15':
            'adb12740e873cd9057aaf42885b05316ef8746e3cb25e05380af3433621513a1',
        '7f8f1788f4d979429adc185e872fc466410dd415ac18939d35609b4859c31fc1':
            'c1d5a2000ca1eb7c71bfa10555b4e99b0fa92aee1a4663e48c2258ed181b8fc4',
    },
}


def _statement_coverage_predecessor(code_hashes):
    if all(code_hashes.get(path) in versions for path, versions in _STATEMENT_COVERAGE_PREDECESSORS.items()):
        return code_hashes | {path: versions[code_hashes[path]]
                              for path, versions in _STATEMENT_COVERAGE_PREDECESSORS.items()}
    return None

def _capital_evidence_predecessor(code_hashes):
    code_hashes = _statement_coverage_predecessor(code_hashes) or code_hashes
    if all(code_hashes.get(path) in versions for path, versions in _CAPITAL_EVIDENCE_PREDECESSORS.items()):
        return code_hashes | {path: versions[code_hashes[path]]
                              for path, versions in _CAPITAL_EVIDENCE_PREDECESSORS.items()}
    return None

def _source_resolution_predecessor(code_hashes):
    if not all(code_hashes.get(path) in versions for path, versions in _SOURCE_RESOLUTION_PREDECESSORS.items()):
        return None
    previous = dict(code_hashes)
    for path, versions in _SOURCE_RESOLUTION_PREDECESSORS.items():
        digest = versions[code_hashes[path]]
        if digest is None:
            del previous[path]
        else:
            previous[path] = digest
    return previous

def _confirmation_history_predecessor(code_hashes):
    code_hashes = _capital_evidence_predecessor(code_hashes) or code_hashes
    code_hashes = _source_resolution_predecessor(code_hashes) or code_hashes
    path = 'cgt_matching/application_confirmations.py'
    prior = _CONFIRMATION_HISTORY_PREDECESSORS.get(code_hashes.get(path))
    return code_hashes | {path: prior} if prior else None


def _provisional_option_predecessor(code_hashes):
    code_hashes = _confirmation_history_predecessor(code_hashes) or code_hashes
    if all(code_hashes.get(path) in versions for path, versions in _PROVISIONAL_OPTION_PREDECESSORS.items()):
        return code_hashes | {path: versions[code_hashes[path]]
                              for path, versions in _PROVISIONAL_OPTION_PREDECESSORS.items()}
    return None


def _policy_extraction_approval_matches(saved, current, result):
    if not isinstance(saved, dict) or saved.keys() != current.keys():
        return False
    if any(saved[key] != current[key] for key in current if key != 'investment'):
        return False
    calculation_code = result.code_hashes
    manifests = _previous_code_manifests(calculation_code)
    coverage = _statement_coverage_predecessor(calculation_code)
    if coverage is not None:
        calculation_code = coverage
        manifests.extend((coverage, *_previous_code_manifests(coverage)))
    capital = _capital_evidence_predecessor(calculation_code)
    if capital is not None:
        calculation_code = capital
        manifests.extend((capital, *_previous_code_manifests(capital)))
    resolver = _source_resolution_predecessor(calculation_code)
    if resolver is not None:
        manifests.extend((resolver, *_previous_code_manifests(resolver)))
    confirmation = _confirmation_history_predecessor(calculation_code)
    if confirmation is not None:
        manifests.extend((confirmation, *_previous_code_manifests(confirmation)))
    predecessor = _provisional_option_predecessor(calculation_code)
    if predecessor is not None:
        manifests.extend((predecessor, *_previous_code_manifests(predecessor)))
    return any(saved['investment'] == _investment_binding(result, previous) for previous in manifests)


def claim_path(directory, year):
    # Same ignored, per-year local directory as personal input persistence.
    return Path(directory)/'personal-inputs'/'{}-{}-ftcr.json'.format(year,year+1)


def historical_claim_notice(directory, year, result):
    """Explain a stale historical claim using existing reconciliation evidence."""
    if not claim_path(directory, year).exists() or result is None or result.tax_year_start != year:
        return ''
    income = result.investment_income.result
    end = date(year+1,4,5)
    corrections = {leg.source for group in getattr(income,'reconciliations',())
                   for leg in group.withholding if leg.event_date > end}
    if not corrections:
        return ''
    return ('The existing {}/{} FTCR claim requires checking against corrected withholding '
        '({} later withholding records). Review it in {}/{} → Export → Foreign Tax Credit Relief. '
        'The saved claim is retained; it has not been reconfirmed or approved. '
        'Investment income and actual withholding are calculated independently.').format(
            year,str(year+1)[-2:],len(corrections),year,str(year+1)[-2:])


def _ftcr_policy(directory, year, annual_policies):
    if annual_policies is None:
        annual_policies = resolve_annual_policies(directory, year)
    if annual_policies.year != year:
        raise ValueError('Annual policies belong to a different tax year.')
    selected = annual_policies.liability
    if selected is None:
        raise ValueError(annual_policies.liability_error)
    return selected


def _legacy_claim_matches(saved, hashes, result, liability, selected):
    if _policy_extraction_approval_matches(saved, hashes, result):
        return True
    legacy = selected.legacy
    if legacy is None:
        return False
    record = legacy.snapshot(selected.values)
    policy_hash = record['sha256']
    if legacy.revision_sha256:
        policy_hash = _hash((policy_hash, legacy.revision_sha256))
    legacy_view = dict(liability, policy_snapshot=record) if liability is not None else None
    prior = dict(hashes, policy=policy_hash, liability=_hash(legacy_view))
    return _policy_extraction_approval_matches(saved, prior, result)


def binding(year, personal, result, liability, directory=None, *, annual_policies=None):
    if getattr(result, 'partial_share_pools', False) and result.tax_year_start == year:
        raise ValueError('Annual tax credit reporting requires resolution of the excluded holdings.')
    if getattr(getattr(result, 'option_calculation', None), 'provisional', None) is not None:
        raise ValueError('Annual tax credit reporting requires complete option statement and matching coverage.')
    selected = _ftcr_policy(directory, year, annual_policies)
    current_policy = selected.snapshot()
    if result is None or result.tax_year_start != year:
        raise ValueError('A current {}/{} investment snapshot is needed to save an FTCR choice.'.format(year,str(year+1)[-2:]))
    record=liability.get('policy_snapshot') if liability else None
    if record is None and not selected.bundled:
        raise ValueError('Recalculate liability using the current configured tax policy before saving FTCR.')
    if record is not None and record!=current_policy:
        raise ValueError('Tax policy changed. Recalculate liability and reconfirm any application claim.')
    p=personal or {}
    inputs={name:p.get(name) for name in PERSONAL_AMOUNTS+(
        'taxpayer_region','residence_basis','personal_pension_payment_basis')}
    previous_interest, untaxed_interest, taxed_interest_net = outside_uk_interest(p)
    if previous_interest is None:
        inputs[LEGACY_UK_INTEREST] = untaxed_interest
    if taxed_interest_net:
        inputs[TAXED_UK_INTEREST] = taxed_interest_net
    if p.get(PENSION_AMOUNT):
        inputs[PENSION_CONFIRMED] = p.get(PENSION_CONFIRMED)
        inputs[RELEVANT_EARNINGS] = p.get(RELEVANT_EARNINGS)
    hashes=dict(personal=_hash(inputs),investment=_investment_binding(result, result.code_hashes),
                liability=_hash(liability))
    hashes['policy']=current_policy['sha256']
    income=result.investment_income.result
    decisions=_hash(income.ftcr_items if income is not None else ())
    return hashes,decisions


def _approved(year, amount, liability):
    if (liability is None or liability.get('tax_year_start')!=year or
            liability.get('ftcr_gbp') is None or liability.get('hs263') is None or
            liability['hs263'].get('calculation_view')!='exact_ledger'):
        raise ValueError('A supported permitted credit is needed before confirming an application claim.')
    schedule=dict(liability['hs263'])
    schedule['rows']=tuple(Hs263Row(**r) for r in schedule['rows'])
    # Reuse established HS263 claim validation, not a new eligibility decision.
    return _claim(FtcrClaimDecision(year,FTCR_APPROVED,amount,
        schedule['calculation_view'],'Investor confirmation in Export',True),
        year,Hs263Schedule(**schedule))


def _read_choice(path, year):
    """Read the existing local format; reading alone never validates approval."""
    raw=json.loads(path.read_text(encoding='utf8'),object_pairs_hook=_object,
        parse_float=_no_number,parse_constant=_no_number)
    if (not isinstance(raw,dict) or set(raw)!=FIELDS or
            type(raw['format_version']) is not int or raw['format_version']!=1 or
            type(raw['tax_year_start']) is not int or raw['tax_year_start']!=year or
            type(raw['reviewed']) is not bool or
            raw['calculation_view'] not in ('exact_ledger','hmrc_online') or
            not isinstance(raw['decision_reference'],str) or not raw['decision_reference'].strip()):
        raise ValueError('The saved FTCR choice has an unsupported format.')
    return raw


def saved_choice(directory, year, personal, result, liability, *, diagnostics=None, annual_policies=None):
    state=dict(choice=None,claim=None,message='',readable=True)
    path=claim_path(directory,year)
    if not path.exists():
        return state
    try:
        raw=_read_choice(path,year)
    except (OSError,ValueError) as error:
        notice = historical_claim_notice(directory,year,result)
        state.update(readable=False,message=(notice+' ' if notice else '')+
            'Saved FTCR choice could not be opened; it will not be overwritten. '+str(error))
        return state
    try:
        hashes,decisions=binding(year,personal,result,liability,directory,annual_policies=annual_policies)
    except (ValueError,TypeError,OSError) as error:
        if diagnostics is not None:
            diagnostics['blocker'] = str(error)
        notice = historical_claim_notice(directory,year,result)
        state['message'] = (notice+' ' if notice else '')+str(error)
        return state
    try:
        saved_hashes = raw['input_sha256']
        if (raw['decisions_sha256'] != decisions or raw['fx_method'] != result.fx_method
                or (saved_hashes != hashes
                    and not _legacy_claim_matches(saved_hashes, hashes, result, liability,
                                                  _ftcr_policy(directory, year, annual_policies)))):
            if diagnostics is not None:
                changed = [key for key, digest in hashes.items()
                           if isinstance(saved_hashes, dict) and isinstance(saved_hashes.get(key), str)
                           and saved_hashes[key] != digest]
                if isinstance(raw['decisions_sha256'], str) and raw['decisions_sha256'] != decisions:
                    changed.append('eligibility')
                if isinstance(raw['fx_method'], str) and raw['fx_method'] != result.fx_method:
                    changed.append('fx_method')
                diagnostics['changed'] = tuple(changed)
            raise ValueError('Inputs or calculation changed. Choose again and reconfirm any application claim.')
        if raw['calculation_view']=='hmrc_online':
            if raw['claimed_amount_gbp'] is not None or raw['reviewed'] or raw['approved_total_liability_gbp'] is not None:
                raise ValueError('The saved online choice cannot contain an approved application claim.')
            state['choice']=ONLINE
        else:
            if (raw['reviewed'] is not True or liability is None or
                    raw['claimed_amount_gbp']!=str(liability.get('ftcr_gbp')) or
                    raw['approved_total_liability_gbp']!=str(liability.get('total_liability_gbp'))):
                raise ValueError('The saved claim differs from the supported credit; reconfirmation is needed.')
            state['claim']=_approved(year,Decimal(raw['claimed_amount_gbp']),liability).claimed_amount_gbp
            state['choice']=APPLICATION
    except (ValueError,TypeError,OSError) as error:
        notice = historical_claim_notice(directory,year,result)
        state.update(choice=None,claim=None,message=(notice+' ' if notice else '')+str(error))
    return state


def historical_comparison(directory, year, personal, result, liability, state=None, *, annual_policies=None):
    """Read-only original-year presentation over existing cash and UK-cap facts.

    Never calculate another year, infer a filing, or use an old claim as a new
    eligibility input. Unreconciled groups retain their existing evidence needs.
    """
    from cgt_matching.application_income import _group
    if result is not None and result.tax_year_start != year:
        return None
    income=result.investment_income.result if result is not None else None
    if not claim_path(directory,year).exists():
        return None
    start,end=date(year,4,6),date(year+1,4,5)
    events=getattr(getattr(income,'ledger',None),'events',())
    keys={_group(e) for e in events if e.broker_type in ('Dividends','Payment In Lieu Of Dividends')
          and start<=e.event_date<=end}
    affected={_group(e) for e in events if e.broker_type=='Withholding Tax'
              and e.event_date>end and _group(e) in keys}
    if income is not None and not affected:
        return None
    model=dict(saved_claim=None,current_credit=None,difference=None,records=(),
        dependencies=(),status='comparison_unavailable',requires_review=True)
    dependencies=[]
    try:
        raw=_read_choice(claim_path(directory,year),year)
        if raw['calculation_view']=='hmrc_online':
            return None  # An online reporting choice is not a saved application claim.
        amount=raw['claimed_amount_gbp']
        if (raw['reviewed'] is not True or not isinstance(amount,str) or not amount.strip()
                or amount!=amount.strip()):
            raise ValueError('The saved application claim has no reviewed exact GBP amount.')
        amount=Decimal(amount)
        if not amount.is_finite() or amount<0:
            raise ValueError('The saved application claim amount must be finite and nonnegative.')
        model['saved_claim']=amount
    except (OSError,ValueError,InvalidOperation) as error:
        dependencies.append('Saved application claim cannot be compared: '+str(error))
    # Existing reconciliation supplies roles and refund pairing, not this view.
    roles={l.source:l for g in getattr(income,'reconciliations',()) for l in g.withholding}
    conversions={c.source:c for c in getattr(income,'conversions',())}
    rows=[]
    for event in events:
        if _group(event) not in affected or event.broker_type not in (
                'Dividends','Payment In Lieu Of Dividends','Withholding Tax'):
            continue
        conversion=conversions.get(event.source)
        leg=roles.get(event.source)
        rows.append({'Source':'{}:{}'.format(event.source.canonical_id,event.source.version_id),
            'Investment':event.broker_symbol,'Account':event.account_id,'Action':event.action_id,
            'Selected UK year':'{}/{}'.format(year,str(year+1)[-2:]),
            'Date':str(event.event_date),'Type':event.broker_type,
            'Role':leg.role if leg else 'distribution' if event.broker_type!='Withholding Tax' else 'unreconciled tax',
            'Amount':str(event.amount),'Currency':event.currency,
            'Exact GBP':str(conversion.exact_gbp) if conversion else 'Unavailable',
            'FX date':str(conversion.fx_rate_date or conversion.rate_month) if conversion else 'Unavailable',
            'FX evidence':conversion.rate_provenance if conversion else 'Unavailable',
            'Paired source':'{}:{}'.format(leg.paired_source.canonical_id,leg.paired_source.version_id)
                if leg and leg.paired_source else '',
            'Later correction':event.broker_type=='Withholding Tax' and event.event_date>end})
    model['records']=tuple(rows)
    if result is None or income is None:
        liability=None  # A cap cannot be supported without this year's snapshot.
    if liability is None:
        # Reuse the same selected-year adapter only to recover its exact missing
        # dependency (Export already attempted it); never rerun matching/history.
        from application_liability import application_liability
        try:
            selected = _ftcr_policy(directory, year, annual_policies)
            liability = application_liability(year, personal, result, policy=selected.values,
                                              policy_record=selected.snapshot())
        except (ValueError,OSError) as error:
            dependencies.append(str(error))
    for name in ('shares','purchased_options','written_options','offshore_income_gains','investment_income'):
        if result is None:
            break
        category=getattr(result,name)
        dependencies.extend(q.message for q in category.requirements)
        if category.technical_error:
            dependencies.append(name+': '+category.technical_error)
    dependencies.extend(q.message for q in getattr(income,'requirements',())
        if q.code not in ('income_prior_period','income_ftcr_attribution'))
    dependencies.extend(q.message for q in getattr(income,'reporting_requirements',()))
    if liability is not None:
        if liability.get('tax_year_start')!=year:
            dependencies.append('The UK tax-cap calculation belongs to a different tax year.')
        elif liability.get('ftcr_gbp') is None or liability.get('hs263') is None:
            dependencies.append(liability.get('credit_limitation') or 'The selected year has no supported UK tax-cap calculation.')
        elif liability['hs263'].get('calculation_view')!='exact_ledger':
            dependencies.append('The current UK tax cap is not the supported exact-ledger calculation view.')
        else:
            model['current_credit']=liability['ftcr_gbp']
    if personal is not None:
        missing=missing_personal_amounts(personal)
        if missing:
            dependencies.append('Unanswered personal amounts for this year: '+', '.join(missing))
    if model['saved_claim'] is not None and model['current_credit'] is not None:
        with localcontext(Context(prec=200)):
            model['difference']=model['current_credit']-model['saved_claim']
        state=state if state is not None else saved_choice(directory,year,personal,result,liability)
        model['requires_review']=state['claim'] is None
        model['status']=('current_confirmed_choice' if not model['requires_review'] else
            'same_amount_requires_review' if model['difference']==0 else 'changed_amount_requires_review')
    model['dependencies']=tuple(dict.fromkeys(dependencies))
    return model


def previous_choice(directory, year):
    """Display a previous method/amount without treating it as current approval."""
    path=claim_path(directory,year)
    previous=dict(choice=None,claim=None,exists=path.exists())
    if not path.exists():
        return previous
    try:
        raw=_read_choice(path,year)
        if raw['calculation_view']=='hmrc_online':
            if raw['claimed_amount_gbp'] is None and raw['reviewed'] is False and raw['approved_total_liability_gbp'] is None:
                previous['choice']=ONLINE
        elif (raw['reviewed'] is True and isinstance(raw['claimed_amount_gbp'],str)
                and raw['claimed_amount_gbp']==raw['claimed_amount_gbp'].strip()):
            amount=Decimal(raw['claimed_amount_gbp'])
            if amount.is_finite() and amount>=0:
                previous.update(choice=APPLICATION,claim=amount)
    except (OSError,ValueError,InvalidOperation):
        pass  # Existing saved_choice/save_choice retain all validation/protection.
    return previous


def save_choice(directory, year, personal, result, liability, choice, confirmed=False, *, annual_policies=None):
    if choice not in CHOICES:
        raise ValueError('Choose how to report Foreign Tax Credit Relief.')
    if not saved_choice(directory,year,personal,result,liability)['readable']:
        raise ValueError('The unreadable saved FTCR choice must be resolved before saving.')
    hashes,decisions=binding(year,personal,result,liability,directory,annual_policies=annual_policies)
    amount=None
    if choice==APPLICATION:
        if confirmed is not True:
            raise ValueError('Explicitly confirm the calculated eligible FTCR before saving the claim.')
        amount=_approved(year,liability.get('ftcr_gbp') if liability else None,liability).claimed_amount_gbp
    raw=dict(format_version=1,tax_year_start=year,fx_method=result.fx_method,
        calculation_view='exact_ledger' if choice==APPLICATION else 'hmrc_online',
        claimed_amount_gbp=str(amount) if amount is not None else None,
        reviewed=choice==APPLICATION,decision_reference='Investor choice saved in Export',
        input_sha256=hashes,decisions_sha256=decisions,
        approved_total_liability_gbp=str(liability['total_liability_gbp']) if amount is not None else None)
    path=claim_path(directory,year)
    path.parent.mkdir(exist_ok=True)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent),delete=False) as handle:
            temporary=Path(handle.name)
            handle.write(json.dumps(raw,indent=2).encode('utf8'))
        os.replace(str(temporary),str(path))
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return saved_choice(directory,year,personal,result,liability,annual_policies=annual_policies)
