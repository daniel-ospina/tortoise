-- Migration 20261216235959: Backfill pre-SKOS public.point.tags into core:topics Concepts and TAGGED relations (#16497)
-- ----------------------------------------------------------------------------
-- Forward-renumbered from 20261216140000 (#1235/#2240): that version was merged
-- unapplied (no prod schema_migrations row), and its normalization was corrected
-- to exact Python str.lower() parity before it ever ran in production.
-- Parent epic: #15705 (Unified SKOS ConceptScheme & Concept taxonomy).
-- Production safety (#16191):
--   - Bounded lock_timeout and statement_timeout.
--   - No ALTER TABLE, no UPDATE/DELETE on public.point (Step 3 acquires brief
--     FOR SHARE row locks on backfilled pre-SKOS Points until FK checks finish).
--   - Skips any Point that already carries a TAGGED row in public.relation so
--     post-SKOS Points (whose tags were resolved by the live ConceptResolver)
--     are never polluted with duplicate Concepts or extra TAGGED edges.
--   - One normalization helper function is created and dropped inside this
--     migration (following #16191's cleanup), leaving no residual function.
--   - Idempotent ON CONFLICT DO NOTHING on every insert.
--   - Zero orphan node_identity rows when a matching Topic Concept already exists
--     (matched by slug, normalized pref_label, normalized alt_labels, or
--     deterministic node_key — including runtime ULID Concepts or concurrent writers).
--   - Exact Python normalize_tag_name() parity: all 29 Python str.split()
--     whitespace code points plus Python str.lower() (full Unicode mapping,
--     Final_Sigma and U+0130 expansion), so deterministic cpt_<sha256[:16]>
--     IDs match tortoise/ids.py::deterministic_tag_id byte-for-byte.

SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';

-- Python str.lower() parity for migration normalization (#16497).
-- PostgreSQL lower() applies locale/per-codepoint simple case mapping, which
-- diverges from Python str.lower() used by tortoise/ids.py::normalize_tag_name
-- (e.g. 'ΟΣ' -> 'ος' with final sigma and 'İ' -> 'i' + U+0307). This helper
-- encodes CPython's Unicode single-char lowercase table plus the Final_Sigma
-- context rule, and collapses Python str.split() whitespace. Created and
-- dropped inside this migration (no leftover helper, following #16191).
CREATE OR REPLACE FUNCTION public._skos_16497_normalize_tag(raw text)
RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT SECURITY INVOKER SET search_path = ''
AS $fn$
DECLARE
    cased constant text := $cased$[\u0041-\u005A\u0061-\u007A\u00AA\u00B5\u00BA\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u01BA\u01BC-\u01BF\u01C4-\u0293\u0295-\u02AF\u0370-\u0373\u0376\u0377\u037B-\u037D\u037F\u0386\u0388-\u038A\u038C\u038E-\u03A1\u03A3-\u03F5\u03F7-\u0481\u048A-\u052F\u0531-\u0556\u0560-\u0588\u10A0-\u10C5\u10C7\u10CD\u10D0-\u10FA\u10FD-\u10FF\u13A0-\u13F5\u13F8-\u13FD\u1C80-\u1C88\u1C90-\u1CBA\u1CBD-\u1CBF\u1D00-\u1D2B\u1D6B-\u1D77\u1D79-\u1D9A\u1E00-\u1F15\u1F18-\u1F1D\u1F20-\u1F45\u1F48-\u1F4D\u1F50-\u1F57\u1F59\u1F5B\u1F5D\u1F5F-\u1F7D\u1F80-\u1FB4\u1FB6-\u1FBC\u1FBE\u1FC2-\u1FC4\u1FC6-\u1FCC\u1FD0-\u1FD3\u1FD6-\u1FDB\u1FE0-\u1FEC\u1FF2-\u1FF4\u1FF6-\u1FFC\u2102\u2107\u210A-\u2113\u2115\u2119-\u211D\u2124\u2126\u2128\u212A-\u212D\u212F-\u2134\u2139\u213C-\u213F\u2145-\u2149\u214E\u2160-\u217F\u2183\u2184\u24B6-\u24E9\u2C00-\u2C7B\u2C7E-\u2CE4\u2CEB-\u2CEE\u2CF2\u2CF3\u2D00-\u2D25\u2D27\u2D2D\uA640-\uA66D\uA680-\uA69B\uA722-\uA76F\uA771-\uA787\uA78B-\uA78E\uA790-\uA7CA\uA7D0\uA7D1\uA7D3\uA7D5-\uA7D9\uA7F5\uA7F6\uA7FA\uAB30-\uAB5A\uAB60-\uAB68\uAB70-\uABBF\uFB00-\uFB06\uFB13-\uFB17\uFF21-\uFF3A\uFF41-\uFF5A\U00010400-\U0001044F\U000104B0-\U000104D3\U000104D8-\U000104FB\U00010570-\U0001057A\U0001057C-\U0001058A\U0001058C-\U00010592\U00010594\U00010595\U00010597-\U000105A1\U000105A3-\U000105B1\U000105B3-\U000105B9\U000105BB\U000105BC\U00010C80-\U00010CB2\U00010CC0-\U00010CF2\U000118A0-\U000118DF\U00016E40-\U00016E7F\U0001D400-\U0001D454\U0001D456-\U0001D49C\U0001D49E\U0001D49F\U0001D4A2\U0001D4A5\U0001D4A6\U0001D4A9-\U0001D4AC\U0001D4AE-\U0001D4B9\U0001D4BB\U0001D4BD-\U0001D4C3\U0001D4C5-\U0001D505\U0001D507-\U0001D50A\U0001D50D-\U0001D514\U0001D516-\U0001D51C\U0001D51E-\U0001D539\U0001D53B-\U0001D53E\U0001D540-\U0001D544\U0001D546\U0001D54A-\U0001D550\U0001D552-\U0001D6A5\U0001D6A8-\U0001D6C0\U0001D6C2-\U0001D6DA\U0001D6DC-\U0001D6FA\U0001D6FC-\U0001D714\U0001D716-\U0001D734\U0001D736-\U0001D74E\U0001D750-\U0001D76E\U0001D770-\U0001D788\U0001D78A-\U0001D7A8\U0001D7AA-\U0001D7C2\U0001D7C4-\U0001D7CB\U0001DF00-\U0001DF09\U0001DF0B-\U0001DF1E\U0001DF25-\U0001DF2A\U0001E900-\U0001E943\U0001F130-\U0001F149\U0001F150-\U0001F169\U0001F170-\U0001F189]$cased$;
    ignorable constant text := $ign$[\u0027\u002E\u003A\u005E\u0060\u00A8\u00AD\u00AF\u00B4\u00B7\u00B8\u02B0-\u036F\u0374\u0375\u037A\u0384\u0385\u0387\u0483-\u0489\u0559\u055F\u0591-\u05BD\u05BF\u05C1\u05C2\u05C4\u05C5\u05C7\u05F4\u0600-\u0605\u0610-\u061A\u061C\u0640\u064B-\u065F\u0670\u06D6-\u06DD\u06DF-\u06E8\u06EA-\u06ED\u070F\u0711\u0730-\u074A\u07A6-\u07B0\u07EB-\u07F5\u07FA\u07FD\u0816-\u082D\u0859-\u085B\u0888\u0890\u0891\u0898-\u089F\u08C9-\u0902\u093A\u093C\u0941-\u0948\u094D\u0951-\u0957\u0962\u0963\u0971\u0981\u09BC\u09C1-\u09C4\u09CD\u09E2\u09E3\u09FE\u0A01\u0A02\u0A3C\u0A41\u0A42\u0A47\u0A48\u0A4B-\u0A4D\u0A51\u0A70\u0A71\u0A75\u0A81\u0A82\u0ABC\u0AC1-\u0AC5\u0AC7\u0AC8\u0ACD\u0AE2\u0AE3\u0AFA-\u0AFF\u0B01\u0B3C\u0B3F\u0B41-\u0B44\u0B4D\u0B55\u0B56\u0B62\u0B63\u0B82\u0BC0\u0BCD\u0C00\u0C04\u0C3C\u0C3E-\u0C40\u0C46-\u0C48\u0C4A-\u0C4D\u0C55\u0C56\u0C62\u0C63\u0C81\u0CBC\u0CBF\u0CC6\u0CCC\u0CCD\u0CE2\u0CE3\u0D00\u0D01\u0D3B\u0D3C\u0D41-\u0D44\u0D4D\u0D62\u0D63\u0D81\u0DCA\u0DD2-\u0DD4\u0DD6\u0E31\u0E34-\u0E3A\u0E46-\u0E4E\u0EB1\u0EB4-\u0EBC\u0EC6\u0EC8-\u0ECE\u0F18\u0F19\u0F35\u0F37\u0F39\u0F71-\u0F7E\u0F80-\u0F84\u0F86\u0F87\u0F8D-\u0F97\u0F99-\u0FBC\u0FC6\u102D-\u1030\u1032-\u1037\u1039\u103A\u103D\u103E\u1058\u1059\u105E-\u1060\u1071-\u1074\u1082\u1085\u1086\u108D\u109D\u10FC\u135D-\u135F\u1712-\u1714\u1732\u1733\u1752\u1753\u1772\u1773\u17B4\u17B5\u17B7-\u17BD\u17C6\u17C9-\u17D3\u17D7\u17DD\u180B-\u180F\u1843\u1885\u1886\u18A9\u1920-\u1922\u1927\u1928\u1932\u1939-\u193B\u1A17\u1A18\u1A1B\u1A56\u1A58-\u1A5E\u1A60\u1A62\u1A65-\u1A6C\u1A73-\u1A7C\u1A7F\u1AA7\u1AB0-\u1ACE\u1B00-\u1B03\u1B34\u1B36-\u1B3A\u1B3C\u1B42\u1B6B-\u1B73\u1B80\u1B81\u1BA2-\u1BA5\u1BA8\u1BA9\u1BAB-\u1BAD\u1BE6\u1BE8\u1BE9\u1BED\u1BEF-\u1BF1\u1C2C-\u1C33\u1C36\u1C37\u1C78-\u1C7D\u1CD0-\u1CD2\u1CD4-\u1CE0\u1CE2-\u1CE8\u1CED\u1CF4\u1CF8\u1CF9\u1D2C-\u1D6A\u1D78\u1D9B-\u1DFF\u1FBD\u1FBF-\u1FC1\u1FCD-\u1FCF\u1FDD-\u1FDF\u1FED-\u1FEF\u1FFD\u1FFE\u200B-\u200F\u2018\u2019\u2024\u2027\u202A-\u202E\u2060-\u2064\u2066-\u206F\u2071\u207F\u2090-\u209C\u20D0-\u20F0\u2C7C\u2C7D\u2CEF-\u2CF1\u2D6F\u2D7F\u2DE0-\u2DFF\u2E2F\u3005\u302A-\u302D\u3031-\u3035\u303B\u3099-\u309E\u30FC-\u30FE\uA015\uA4F8-\uA4FD\uA60C\uA66F-\uA672\uA674-\uA67D\uA67F\uA69C-\uA69F\uA6F0\uA6F1\uA700-\uA721\uA770\uA788-\uA78A\uA7F2-\uA7F4\uA7F8\uA7F9\uA802\uA806\uA80B\uA825\uA826\uA82C\uA8C4\uA8C5\uA8E0-\uA8F1\uA8FF\uA926-\uA92D\uA947-\uA951\uA980-\uA982\uA9B3\uA9B6-\uA9B9\uA9BC\uA9BD\uA9CF\uA9E5\uA9E6\uAA29-\uAA2E\uAA31\uAA32\uAA35\uAA36\uAA43\uAA4C\uAA70\uAA7C\uAAB0\uAAB2-\uAAB4\uAAB7\uAAB8\uAABE\uAABF\uAAC1\uAADD\uAAEC\uAAED\uAAF3\uAAF4\uAAF6\uAB5B-\uAB5F\uAB69-\uAB6B\uABE5\uABE8\uABED\uFB1E\uFBB2-\uFBC2\uFE00-\uFE0F\uFE13\uFE20-\uFE2F\uFE52\uFE55\uFEFF\uFF07\uFF0E\uFF1A\uFF3E\uFF40\uFF70\uFF9E\uFF9F\uFFE3\uFFF9-\uFFFB\U000101FD\U000102E0\U00010376-\U0001037A\U00010780-\U00010785\U00010787-\U000107B0\U000107B2-\U000107BA\U00010A01-\U00010A03\U00010A05\U00010A06\U00010A0C-\U00010A0F\U00010A38-\U00010A3A\U00010A3F\U00010AE5\U00010AE6\U00010D24-\U00010D27\U00010EAB\U00010EAC\U00010EFD-\U00010EFF\U00010F46-\U00010F50\U00010F82-\U00010F85\U00011001\U00011038-\U00011046\U00011070\U00011073\U00011074\U0001107F-\U00011081\U000110B3-\U000110B6\U000110B9\U000110BA\U000110BD\U000110C2\U000110CD\U00011100-\U00011102\U00011127-\U0001112B\U0001112D-\U00011134\U00011173\U00011180\U00011181\U000111B6-\U000111BE\U000111C9-\U000111CC\U000111CF\U0001122F-\U00011231\U00011234\U00011236\U00011237\U0001123E\U00011241\U000112DF\U000112E3-\U000112EA\U00011300\U00011301\U0001133B\U0001133C\U00011340\U00011366-\U0001136C\U00011370-\U00011374\U00011438-\U0001143F\U00011442-\U00011444\U00011446\U0001145E\U000114B3-\U000114B8\U000114BA\U000114BF\U000114C0\U000114C2\U000114C3\U000115B2-\U000115B5\U000115BC\U000115BD\U000115BF\U000115C0\U000115DC\U000115DD\U00011633-\U0001163A\U0001163D\U0001163F\U00011640\U000116AB\U000116AD\U000116B0-\U000116B5\U000116B7\U0001171D-\U0001171F\U00011722-\U00011725\U00011727-\U0001172B\U0001182F-\U00011837\U00011839\U0001183A\U0001193B\U0001193C\U0001193E\U00011943\U000119D4-\U000119D7\U000119DA\U000119DB\U000119E0\U00011A01-\U00011A0A\U00011A33-\U00011A38\U00011A3B-\U00011A3E\U00011A47\U00011A51-\U00011A56\U00011A59-\U00011A5B\U00011A8A-\U00011A96\U00011A98\U00011A99\U00011C30-\U00011C36\U00011C38-\U00011C3D\U00011C3F\U00011C92-\U00011CA7\U00011CAA-\U00011CB0\U00011CB2\U00011CB3\U00011CB5\U00011CB6\U00011D31-\U00011D36\U00011D3A\U00011D3C\U00011D3D\U00011D3F-\U00011D45\U00011D47\U00011D90\U00011D91\U00011D95\U00011D97\U00011EF3\U00011EF4\U00011F00\U00011F01\U00011F36-\U00011F3A\U00011F40\U00011F42\U00013430-\U00013440\U00013447-\U00013455\U00016AF0-\U00016AF4\U00016B30-\U00016B36\U00016B40-\U00016B43\U00016F4F\U00016F8F-\U00016F9F\U00016FE0\U00016FE1\U00016FE3\U00016FE4\U0001AFF0-\U0001AFF3\U0001AFF5-\U0001AFFB\U0001AFFD\U0001AFFE\U0001BC9D\U0001BC9E\U0001BCA0-\U0001BCA3\U0001CF00-\U0001CF2D\U0001CF30-\U0001CF46\U0001D167-\U0001D169\U0001D173-\U0001D182\U0001D185-\U0001D18B\U0001D1AA-\U0001D1AD\U0001D242-\U0001D244\U0001DA00-\U0001DA36\U0001DA3B-\U0001DA6C\U0001DA75\U0001DA84\U0001DA9B-\U0001DA9F\U0001DAA1-\U0001DAAF\U0001E000-\U0001E006\U0001E008-\U0001E018\U0001E01B-\U0001E021\U0001E023\U0001E024\U0001E026-\U0001E02A\U0001E030-\U0001E06D\U0001E08F\U0001E130-\U0001E13D\U0001E2AE\U0001E2EC-\U0001E2EF\U0001E4EB-\U0001E4EF\U0001E8D0-\U0001E8D6\U0001E944-\U0001E94B\U0001F3FB-\U0001F3FF\U000E0001\U000E0020-\U000E007F\U000E0100-\U000E01EF]$ign$;
    src constant text := $src$ABCDEFGHIJKLMNOPQRSTUVWXYZÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝÞĀĂĄĆĈĊČĎĐĒĔĖĘĚĜĞĠĢĤĦĨĪĬĮĲĴĶĹĻĽĿŁŃŅŇŊŌŎŐŒŔŖŘŚŜŞŠŢŤŦŨŪŬŮŰŲŴŶŸŹŻŽƁƂƄƆƇƉƊƋƎƏƐƑƓƔƖƗƘƜƝƟƠƢƤƦƧƩƬƮƯƱƲƳƵƷƸƼǄǅǇǈǊǋǍǏǑǓǕǗǙǛǞǠǢǤǦǨǪǬǮǱǲǴǶǷǸǺǼǾȀȂȄȆȈȊȌȎȐȒȔȖȘȚȜȞȠȢȤȦȨȪȬȮȰȲȺȻȽȾɁɃɄɅɆɈɊɌɎͰͲͶͿΆΈΉΊΌΎΏΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩΪΫϏϘϚϜϞϠϢϤϦϨϪϬϮϴϷϹϺϽϾϿЀЁЂЃЄЅІЇЈЉЊЋЌЍЎЏАБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯѠѢѤѦѨѪѬѮѰѲѴѶѸѺѼѾҀҊҌҎҐҒҔҖҘҚҜҞҠҢҤҦҨҪҬҮҰҲҴҶҸҺҼҾӀӁӃӅӇӉӋӍӐӒӔӖӘӚӜӞӠӢӤӦӨӪӬӮӰӲӴӶӸӺӼӾԀԂԄԆԈԊԌԎԐԒԔԖԘԚԜԞԠԢԤԦԨԪԬԮԱԲԳԴԵԶԷԸԹԺԻԼԽԾԿՀՁՂՃՄՅՆՇՈՉՊՋՌՍՎՏՐՑՒՓՔՕՖႠႡႢႣႤႥႦႧႨႩႪႫႬႭႮႯႰႱႲႳႴႵႶႷႸႹႺႻႼႽႾႿჀჁჂჃჄჅჇჍᎠᎡᎢᎣᎤᎥᎦᎧᎨᎩᎪᎫᎬᎭᎮᎯᎰᎱᎲᎳᎴᎵᎶᎷᎸᎹᎺᎻᎼᎽᎾᎿᏀᏁᏂᏃᏄᏅᏆᏇᏈᏉᏊᏋᏌᏍᏎᏏᏐᏑᏒᏓᏔᏕᏖᏗᏘᏙᏚᏛᏜᏝᏞᏟᏠᏡᏢᏣᏤᏥᏦᏧᏨᏩᏪᏫᏬᏭᏮᏯᏰᏱᏲᏳᏴᏵᲐᲑᲒᲓᲔᲕᲖᲗᲘᲙᲚᲛᲜᲝᲞᲟᲠᲡᲢᲣᲤᲥᲦᲧᲨᲩᲪᲫᲬᲭᲮᲯᲰᲱᲲᲳᲴᲵᲶᲷᲸᲹᲺᲽᲾᲿḀḂḄḆḈḊḌḎḐḒḔḖḘḚḜḞḠḢḤḦḨḪḬḮḰḲḴḶḸḺḼḾṀṂṄṆṈṊṌṎṐṒṔṖṘṚṜṞṠṢṤṦṨṪṬṮṰṲṴṶṸṺṼṾẀẂẄẆẈẊẌẎẐẒẔẞẠẢẤẦẨẪẬẮẰẲẴẶẸẺẼẾỀỂỄỆỈỊỌỎỐỒỔỖỘỚỜỞỠỢỤỦỨỪỬỮỰỲỴỶỸỺỼỾἈἉἊἋἌἍἎἏἘἙἚἛἜἝἨἩἪἫἬἭἮἯἸἹἺἻἼἽἾἿὈὉὊὋὌὍὙὛὝὟὨὩὪὫὬὭὮὯᾈᾉᾊᾋᾌᾍᾎᾏᾘᾙᾚᾛᾜᾝᾞᾟᾨᾩᾪᾫᾬᾭᾮᾯᾸᾹᾺΆᾼῈΈῊΉῌῘῙῚΊῨῩῪΎῬῸΌῺΏῼΩKÅℲⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫⅬⅭⅮⅯↃⒶⒷⒸⒹⒺⒻⒼⒽⒾⒿⓀⓁⓂⓃⓄⓅⓆⓇⓈⓉⓊⓋⓌⓍⓎⓏⰀⰁⰂⰃⰄⰅⰆⰇⰈⰉⰊⰋⰌⰍⰎⰏⰐⰑⰒⰓⰔⰕⰖⰗⰘⰙⰚⰛⰜⰝⰞⰟⰠⰡⰢⰣⰤⰥⰦⰧⰨⰩⰪⰫⰬⰭⰮⰯⱠⱢⱣⱤⱧⱩⱫⱭⱮⱯⱰⱲⱵⱾⱿⲀⲂⲄⲆⲈⲊⲌⲎⲐⲒⲔⲖⲘⲚⲜⲞⲠⲢⲤⲦⲨⲪⲬⲮⲰⲲⲴⲶⲸⲺⲼⲾⳀⳂⳄⳆⳈⳊⳌⳎⳐⳒⳔⳖⳘⳚⳜⳞⳠⳢⳫⳭⳲꙀꙂꙄꙆꙈꙊꙌꙎꙐꙒꙔꙖꙘꙚꙜꙞꙠꙢꙤꙦꙨꙪꙬꚀꚂꚄꚆꚈꚊꚌꚎꚐꚒꚔꚖꚘꚚꜢꜤꜦꜨꜪꜬꜮꜲꜴꜶꜸꜺꜼꜾꝀꝂꝄꝆꝈꝊꝌꝎꝐꝒꝔꝖꝘꝚꝜꝞꝠꝢꝤꝦꝨꝪꝬꝮꝹꝻꝽꝾꞀꞂꞄꞆꞋꞍꞐꞒꞖꞘꞚꞜꞞꞠꞢꞤꞦꞨꞪꞫꞬꞭꞮꞰꞱꞲꞳꞴꞶꞸꞺꞼꞾꟀꟂꟄꟅꟆꟇꟉꟐꟖꟘꟵＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ𐐀𐐁𐐂𐐃𐐄𐐅𐐆𐐇𐐈𐐉𐐊𐐋𐐌𐐍𐐎𐐏𐐐𐐑𐐒𐐓𐐔𐐕𐐖𐐗𐐘𐐙𐐚𐐛𐐜𐐝𐐞𐐟𐐠𐐡𐐢𐐣𐐤𐐥𐐦𐐧𐒰𐒱𐒲𐒳𐒴𐒵𐒶𐒷𐒸𐒹𐒺𐒻𐒼𐒽𐒾𐒿𐓀𐓁𐓂𐓃𐓄𐓅𐓆𐓇𐓈𐓉𐓊𐓋𐓌𐓍𐓎𐓏𐓐𐓑𐓒𐓓𐕰𐕱𐕲𐕳𐕴𐕵𐕶𐕷𐕸𐕹𐕺𐕼𐕽𐕾𐕿𐖀𐖁𐖂𐖃𐖄𐖅𐖆𐖇𐖈𐖉𐖊𐖌𐖍𐖎𐖏𐖐𐖑𐖒𐖔𐖕𐲀𐲁𐲂𐲃𐲄𐲅𐲆𐲇𐲈𐲉𐲊𐲋𐲌𐲍𐲎𐲏𐲐𐲑𐲒𐲓𐲔𐲕𐲖𐲗𐲘𐲙𐲚𐲛𐲜𐲝𐲞𐲟𐲠𐲡𐲢𐲣𐲤𐲥𐲦𐲧𐲨𐲩𐲪𐲫𐲬𐲭𐲮𐲯𐲰𐲱𐲲𑢠𑢡𑢢𑢣𑢤𑢥𑢦𑢧𑢨𑢩𑢪𑢫𑢬𑢭𑢮𑢯𑢰𑢱𑢲𑢳𑢴𑢵𑢶𑢷𑢸𑢹𑢺𑢻𑢼𑢽𑢾𑢿𖹀𖹁𖹂𖹃𖹄𖹅𖹆𖹇𖹈𖹉𖹊𖹋𖹌𖹍𖹎𖹏𖹐𖹑𖹒𖹓𖹔𖹕𖹖𖹗𖹘𖹙𖹚𖹛𖹜𖹝𖹞𖹟𞤀𞤁𞤂𞤃𞤄𞤅𞤆𞤇𞤈𞤉𞤊𞤋𞤌𞤍𞤎𞤏𞤐𞤑𞤒𞤓𞤔𞤕𞤖𞤗𞤘𞤙𞤚𞤛𞤜𞤝𞤞𞤟𞤠𞤡$src$;
    dst constant text := $dst$abcdefghijklmnopqrstuvwxyzàáâãäåæçèéêëìíîïðñòóôõöøùúûüýþāăąćĉċčďđēĕėęěĝğġģĥħĩīĭįĳĵķĺļľŀłńņňŋōŏőœŕŗřśŝşšţťŧũūŭůűųŵŷÿźżžɓƃƅɔƈɖɗƌǝəɛƒɠɣɩɨƙɯɲɵơƣƥʀƨʃƭʈưʊʋƴƶʒƹƽǆǆǉǉǌǌǎǐǒǔǖǘǚǜǟǡǣǥǧǩǫǭǯǳǳǵƕƿǹǻǽǿȁȃȅȇȉȋȍȏȑȓȕȗșțȝȟƞȣȥȧȩȫȭȯȱȳⱥȼƚⱦɂƀʉʌɇɉɋɍɏͱͳͷϳάέήίόύώαβγδεζηθικλμνξοπρστυφχψωϊϋϗϙϛϝϟϡϣϥϧϩϫϭϯθϸϲϻͻͼͽѐёђѓєѕіїјљњћќѝўџабвгдежзийклмнопрстуфхцчшщъыьэюяѡѣѥѧѩѫѭѯѱѳѵѷѹѻѽѿҁҋҍҏґғҕҗҙқҝҟҡңҥҧҩҫҭүұҳҵҷҹһҽҿӏӂӄӆӈӊӌӎӑӓӕӗәӛӝӟӡӣӥӧөӫӭӯӱӳӵӷӹӻӽӿԁԃԅԇԉԋԍԏԑԓԕԗԙԛԝԟԡԣԥԧԩԫԭԯաբգդեզէըթժիլխծկհձղճմյնշոչպջռսվտրցւփքօֆⴀⴁⴂⴃⴄⴅⴆⴇⴈⴉⴊⴋⴌⴍⴎⴏⴐⴑⴒⴓⴔⴕⴖⴗⴘⴙⴚⴛⴜⴝⴞⴟⴠⴡⴢⴣⴤⴥⴧⴭꭰꭱꭲꭳꭴꭵꭶꭷꭸꭹꭺꭻꭼꭽꭾꭿꮀꮁꮂꮃꮄꮅꮆꮇꮈꮉꮊꮋꮌꮍꮎꮏꮐꮑꮒꮓꮔꮕꮖꮗꮘꮙꮚꮛꮜꮝꮞꮟꮠꮡꮢꮣꮤꮥꮦꮧꮨꮩꮪꮫꮬꮭꮮꮯꮰꮱꮲꮳꮴꮵꮶꮷꮸꮹꮺꮻꮼꮽꮾꮿᏸᏹᏺᏻᏼᏽაბგდევზთიკლმნოპჟრსტუფქღყშჩცძწჭხჯჰჱჲჳჴჵჶჷჸჹჺჽჾჿḁḃḅḇḉḋḍḏḑḓḕḗḙḛḝḟḡḣḥḧḩḫḭḯḱḳḵḷḹḻḽḿṁṃṅṇṉṋṍṏṑṓṕṗṙṛṝṟṡṣṥṧṩṫṭṯṱṳṵṷṹṻṽṿẁẃẅẇẉẋẍẏẑẓẕßạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹỻỽỿἀἁἂἃἄἅἆἇἐἑἒἓἔἕἠἡἢἣἤἥἦἧἰἱἲἳἴἵἶἷὀὁὂὃὄὅὑὓὕὗὠὡὢὣὤὥὦὧᾀᾁᾂᾃᾄᾅᾆᾇᾐᾑᾒᾓᾔᾕᾖᾗᾠᾡᾢᾣᾤᾥᾦᾧᾰᾱὰάᾳὲέὴήῃῐῑὶίῠῡὺύῥὸόὼώῳωkåⅎⅰⅱⅲⅳⅴⅵⅶⅷⅸⅹⅺⅻⅼⅽⅾⅿↄⓐⓑⓒⓓⓔⓕⓖⓗⓘⓙⓚⓛⓜⓝⓞⓟⓠⓡⓢⓣⓤⓥⓦⓧⓨⓩⰰⰱⰲⰳⰴⰵⰶⰷⰸⰹⰺⰻⰼⰽⰾⰿⱀⱁⱂⱃⱄⱅⱆⱇⱈⱉⱊⱋⱌⱍⱎⱏⱐⱑⱒⱓⱔⱕⱖⱗⱘⱙⱚⱛⱜⱝⱞⱟⱡɫᵽɽⱨⱪⱬɑɱɐɒⱳⱶȿɀⲁⲃⲅⲇⲉⲋⲍⲏⲑⲓⲕⲗⲙⲛⲝⲟⲡⲣⲥⲧⲩⲫⲭⲯⲱⲳⲵⲷⲹⲻⲽⲿⳁⳃⳅⳇⳉⳋⳍⳏⳑⳓⳕⳗⳙⳛⳝⳟⳡⳣⳬⳮⳳꙁꙃꙅꙇꙉꙋꙍꙏꙑꙓꙕꙗꙙꙛꙝꙟꙡꙣꙥꙧꙩꙫꙭꚁꚃꚅꚇꚉꚋꚍꚏꚑꚓꚕꚗꚙꚛꜣꜥꜧꜩꜫꜭꜯꜳꜵꜷꜹꜻꜽꜿꝁꝃꝅꝇꝉꝋꝍꝏꝑꝓꝕꝗꝙꝛꝝꝟꝡꝣꝥꝧꝩꝫꝭꝯꝺꝼᵹꝿꞁꞃꞅꞇꞌɥꞑꞓꞗꞙꞛꞝꞟꞡꞣꞥꞧꞩɦɜɡɬɪʞʇʝꭓꞵꞷꞹꞻꞽꞿꟁꟃꞔʂᶎꟈꟊꟑꟗꟙꟶａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ𐐨𐐩𐐪𐐫𐐬𐐭𐐮𐐯𐐰𐐱𐐲𐐳𐐴𐐵𐐶𐐷𐐸𐐹𐐺𐐻𐐼𐐽𐐾𐐿𐑀𐑁𐑂𐑃𐑄𐑅𐑆𐑇𐑈𐑉𐑊𐑋𐑌𐑍𐑎𐑏𐓘𐓙𐓚𐓛𐓜𐓝𐓞𐓟𐓠𐓡𐓢𐓣𐓤𐓥𐓦𐓧𐓨𐓩𐓪𐓫𐓬𐓭𐓮𐓯𐓰𐓱𐓲𐓳𐓴𐓵𐓶𐓷𐓸𐓹𐓺𐓻𐖗𐖘𐖙𐖚𐖛𐖜𐖝𐖞𐖟𐖠𐖡𐖣𐖤𐖥𐖦𐖧𐖨𐖩𐖪𐖫𐖬𐖭𐖮𐖯𐖰𐖱𐖳𐖴𐖵𐖶𐖷𐖸𐖹𐖻𐖼𐳀𐳁𐳂𐳃𐳄𐳅𐳆𐳇𐳈𐳉𐳊𐳋𐳌𐳍𐳎𐳏𐳐𐳑𐳒𐳓𐳔𐳕𐳖𐳗𐳘𐳙𐳚𐳛𐳜𐳝𐳞𐳟𐳠𐳡𐳢𐳣𐳤𐳥𐳦𐳧𐳨𐳩𐳪𐳫𐳬𐳭𐳮𐳯𐳰𐳱𐳲𑣀𑣁𑣂𑣃𑣄𑣅𑣆𑣇𑣈𑣉𑣊𑣋𑣌𑣍𑣎𑣏𑣐𑣑𑣒𑣓𑣔𑣕𑣖𑣗𑣘𑣙𑣚𑣛𑣜𑣝𑣞𑣟𖹠𖹡𖹢𖹣𖹤𖹥𖹦𖹧𖹨𖹩𖹪𖹫𖹬𖹭𖹮𖹯𖹰𖹱𖹲𖹳𖹴𖹵𖹶𖹷𖹸𖹹𖹺𖹻𖹼𖹽𖹾𖹿𞤢𞤣𞤤𞤥𞤦𞤧𞤨𞤩𞤪𞤫𞤬𞤭𞤮𞤯𞤰𞤱𞤲𞤳𞤴𞤵𞤶𞤷𞤸𞤹𞤺𞤻𞤼𞤽𞤾𞤿𞥀𞥁𞥂𞥃$dst$;
BEGIN
    RETURN replace(
        translate(
            regexp_replace(
                btrim(regexp_replace(
                    raw,
                    E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                    ' ', 'g'
                ), ' '),
                '(' || cased || ')(' || ignorable || '*)(\u03A3)(?!(' || ignorable || ')*' || cased || ')',
                E'\\1\\2\u03C2',
                'g'
            ),
            src, dst
        ),
        E'\u0130', E'i\u0307'
    );
END $fn$;

DO $$
BEGIN
    IF public._skos_16497_normalize_tag(E'\u039F\u03A3') <> E'\u03BF\u03C2'
       OR public._skos_16497_normalize_tag(E'\u0130') <> E'i\u0307'
       OR public._skos_16497_normalize_tag(E'\u0130\u03A3') <> E'i\u0307\u03C2'
       OR public._skos_16497_normalize_tag(E'\u4E2D\u03A3') <> E'\u4E2D\u03C3'
       OR public._skos_16497_normalize_tag(E'\u24B6') <> E'\u24D0'
       OR public._skos_16497_normalize_tag(E'A\u0301\u0302\u03A3') <> E'a\u0301\u0302\u03C2' THEN
        RAISE EXCEPTION '20261216235959_record_skos_topics_backfill normalization parity guard failed';
    END IF;
END $$;

-- 1. Ensure the default open `core:topics` ConceptScheme exists for every
--    (org_id, graph_id) holding at least one pre-SKOS Point (no existing TAGGED
--    row) with a valid normalized string tag.
WITH point_tags AS (
    SELECT
        p.org_id,
        p.graph_id,
        public._skos_16497_normalize_tag(elem #>> '{}') AS norm
    FROM public.point p
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
    ) AS elem
    WHERE p.tags IS NOT NULL
      AND jsonb_typeof(p.tags) = 'array'
      AND jsonb_typeof(elem) = 'string'
      AND NOT EXISTS (
          SELECT 1
          FROM public.relation r_ex
          WHERE r_ex.org_id = p.org_id
            AND r_ex.graph_id = p.graph_id
            AND r_ex.src_label = 'Point'
            AND r_ex.src_key = p.node_key
            AND r_ex.rel_type = 'TAGGED'
      )
)
INSERT INTO public.concept_scheme
    (org_id, graph_id, id, slug, role, governance_mode, title, description)
SELECT DISTINCT
    org_id,
    graph_id,
    'cs_core:topics',
    'core:topics',
    'topic',
    'open',
    'Topics',
    'Default open Topic ConceptScheme for Point and entity tags'
FROM point_tags
WHERE norm <> ''
ON CONFLICT DO NOTHING;

-- 2. Materialize missing node_identity + public.concept rows for distinct
--    normalized tags on pre-SKOS Points in each tenant's `core:topics` scheme.
--    Skips any tag that already matches an existing Concept in `core:topics`
--    by slug, normalized pref_label, normalized alt_labels, or deterministic
--    node_key; cleans up any freshly-inserted identity that lost a slug race.
DO $$
DECLARE
    _inserted jsonb;
BEGIN
    WITH point_tags AS (
        SELECT
            p.org_id,
            p.graph_id,
            btrim(regexp_replace(elem #>> '{}', E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+', ' ', 'g'), ' ') AS collapsed,
            public._skos_16497_normalize_tag(elem #>> '{}') AS norm
        FROM public.point p
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
        ) AS elem
        WHERE p.tags IS NOT NULL
          AND jsonb_typeof(p.tags) = 'array'
          AND jsonb_typeof(elem) = 'string'
          AND NOT EXISTS (
              SELECT 1
              FROM public.relation r_ex
              WHERE r_ex.org_id = p.org_id
                AND r_ex.graph_id = p.graph_id
                AND r_ex.src_label = 'Point'
                AND r_ex.src_key = p.node_key
                AND r_ex.rel_type = 'TAGGED'
          )
    ),
    distinct_tags AS (
        SELECT
            org_id,
            graph_id,
            norm
        FROM point_tags
        WHERE collapsed <> ''
        GROUP BY org_id, graph_id, norm
    ),
    missing_concepts AS (
        SELECT
            t.org_id,
            t.graph_id,
            'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16) AS cid
        FROM distinct_tags t
        JOIN public.concept_scheme cs
          ON cs.org_id = t.org_id
         AND cs.graph_id = t.graph_id
         AND cs.slug = 'core:topics'
        WHERE NOT EXISTS (
            SELECT 1
            FROM public.concept c
            WHERE c.org_id = t.org_id
              AND c.graph_id = t.graph_id
              AND c.scheme_id = cs.id
              AND (
                  c.slug = t.norm
                  OR public._skos_16497_normalize_tag(c.pref_label) = t.norm
                  OR EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(c.alt_labels) AS alt
                      WHERE jsonb_typeof(alt) = 'string'
                        AND public._skos_16497_normalize_tag(alt #>> '{}') = t.norm
                  )
              )
        )
          AND NOT EXISTS (
            SELECT 1
            FROM public.concept c2
            WHERE c2.org_id = t.org_id
              AND c2.graph_id = t.graph_id
              AND c2.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        )
    ),
    ins_ni AS (
        INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
        SELECT org_id, graph_id, 'Concept', cid
        FROM missing_concepts
        ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING
        RETURNING org_id, graph_id, node_key
    )
    SELECT coalesce(
        jsonb_agg(jsonb_build_object(
            'org_id', org_id,
            'graph_id', graph_id,
            'node_key', node_key
        )),
        '[]'::jsonb
    )
    INTO _inserted
    FROM ins_ni;

    WITH point_tags AS (
        SELECT
            p.org_id,
            p.graph_id,
            btrim(regexp_replace(elem #>> '{}', E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+', ' ', 'g'), ' ') AS collapsed,
            public._skos_16497_normalize_tag(elem #>> '{}') AS norm
        FROM public.point p
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
        ) AS elem
        WHERE p.tags IS NOT NULL
          AND jsonb_typeof(p.tags) = 'array'
          AND jsonb_typeof(elem) = 'string'
          AND NOT EXISTS (
              SELECT 1
              FROM public.relation r_ex
              WHERE r_ex.org_id = p.org_id
                AND r_ex.graph_id = p.graph_id
                AND r_ex.src_label = 'Point'
                AND r_ex.src_key = p.node_key
                AND r_ex.rel_type = 'TAGGED'
          )
    ),
    distinct_tags AS (
        SELECT
            org_id,
            graph_id,
            norm,
            min(collapsed COLLATE "C") AS pref_label
        FROM point_tags
        WHERE collapsed <> ''
        GROUP BY org_id, graph_id, norm
    ),
    missing_concepts AS (
        SELECT
            t.org_id,
            t.graph_id,
            cs.id AS scheme_id,
            t.norm AS slug,
            t.pref_label,
            'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16) AS cid
        FROM distinct_tags t
        JOIN public.concept_scheme cs
          ON cs.org_id = t.org_id
         AND cs.graph_id = t.graph_id
         AND cs.slug = 'core:topics'
        JOIN public.node_identity ni
          ON ni.org_id = t.org_id
         AND ni.graph_id = t.graph_id
         AND ni.node_label = 'Concept'
         AND ni.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        WHERE NOT EXISTS (
            SELECT 1
            FROM public.concept c
            WHERE c.org_id = t.org_id
              AND c.graph_id = t.graph_id
              AND c.scheme_id = cs.id
              AND (
                  c.slug = t.norm
                  OR public._skos_16497_normalize_tag(c.pref_label) = t.norm
                  OR EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(c.alt_labels) AS alt
                      WHERE jsonb_typeof(alt) = 'string'
                        AND public._skos_16497_normalize_tag(alt #>> '{}') = t.norm
                  )
              )
        )
          AND NOT EXISTS (
            SELECT 1
            FROM public.concept c2
            WHERE c2.org_id = t.org_id
              AND c2.graph_id = t.graph_id
              AND c2.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        )
    )
    INSERT INTO public.concept (
        org_id,
        graph_id,
        node_key,
        node_label,
        id,
        scheme_id,
        slug,
        pref_label,
        alt_labels,
        status,
        origin,
        behavior,
        props
    )
    SELECT
        org_id,
        graph_id,
        cid,
        'Concept',
        cid,
        scheme_id,
        slug,
        pref_label,
        '[]'::jsonb,
        'live',
        'runtime',
        '{}'::jsonb,
        '{}'::jsonb
    FROM missing_concepts
    ON CONFLICT DO NOTHING;

    IF jsonb_array_length(_inserted) > 0 THEN
        DELETE FROM public.node_identity ni
        USING jsonb_to_recordset(_inserted) AS ins(org_id text, graph_id text, node_key text)
        WHERE ni.org_id = ins.org_id
          AND ni.graph_id = ins.graph_id
          AND ni.node_label = 'Concept'
          AND ni.node_key = ins.node_key
          AND NOT EXISTS (
              SELECT 1
              FROM public.concept c
              WHERE c.org_id = ni.org_id
                AND c.graph_id = ni.graph_id
                AND c.node_key = ni.node_key
          );
    END IF;
END $$;

-- 3. Backfill public.relation ('TAGGED') for pre-SKOS Points (Points with no
--    existing TAGGED row), resolving each tag by slug -> pref_label ->
--    alt_labels -> deterministic ID (ordered live -> draft -> superseded) and
--    following superseded_by chains to a live Concept when available.
--    Re-checks p.tags membership and absence of prior TAGGED rows under
--    FOR SHARE OF p so concurrent updates never materialize stale edges.
WITH RECURSIVE superseded_chain AS (
    SELECT
        c.org_id,
        c.graph_id,
        c.node_key AS start_key,
        c.node_key AS cur_key,
        c.status AS cur_status,
        c.superseded_by AS next_key,
        ARRAY[c.node_key] AS visited,
        0 AS depth
    FROM public.concept c
    WHERE c.status = 'superseded'
      AND c.superseded_by IS NOT NULL
    UNION ALL
    SELECT
        sc.org_id,
        sc.graph_id,
        sc.start_key,
        nxt.node_key AS cur_key,
        nxt.status AS cur_status,
        nxt.superseded_by AS next_key,
        sc.visited || nxt.node_key,
        sc.depth + 1
    FROM superseded_chain sc
    JOIN public.concept nxt
      ON nxt.org_id = sc.org_id
     AND nxt.graph_id = sc.graph_id
     AND nxt.node_key = sc.next_key
    WHERE sc.cur_status = 'superseded'
      AND sc.next_key IS NOT NULL
      AND NOT (nxt.node_key = ANY(sc.visited))
      AND sc.depth < 10
),
live_successor AS (
    SELECT DISTINCT ON (org_id, graph_id, start_key)
        org_id,
        graph_id,
        start_key,
        cur_key AS live_key
    FROM superseded_chain
    WHERE cur_status = 'live'
    ORDER BY org_id, graph_id, start_key, depth ASC
),
point_tags AS (
    SELECT
        p.org_id,
        p.graph_id,
        p.node_key AS point_key,
        public._skos_16497_normalize_tag(elem #>> '{}') AS norm
    FROM public.point p
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
    ) AS elem
    WHERE p.tags IS NOT NULL
      AND jsonb_typeof(p.tags) = 'array'
      AND jsonb_typeof(elem) = 'string'
      AND NOT EXISTS (
          SELECT 1
          FROM public.relation r_ex
          WHERE r_ex.org_id = p.org_id
            AND r_ex.graph_id = p.graph_id
            AND r_ex.src_label = 'Point'
            AND r_ex.src_key = p.node_key
            AND r_ex.rel_type = 'TAGGED'
      )
),
matched_concepts AS (
    SELECT
        pt.org_id,
        pt.graph_id,
        pt.point_key,
        pt.norm,
        best.node_key AS matched_key
    FROM point_tags pt
    JOIN public.concept_scheme cs
      ON cs.org_id = pt.org_id
     AND cs.graph_id = pt.graph_id
     AND cs.slug = 'core:topics'
    CROSS JOIN LATERAL (
        SELECT c.node_key
        FROM public.concept c
        WHERE c.org_id = pt.org_id
          AND c.graph_id = pt.graph_id
          AND c.scheme_id = cs.id
          AND (
              c.slug = pt.norm
              OR public._skos_16497_normalize_tag(c.pref_label) = pt.norm
              OR EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(c.alt_labels) AS alt
                  WHERE jsonb_typeof(alt) = 'string'
                    AND public._skos_16497_normalize_tag(alt #>> '{}') = pt.norm
              )
              OR c.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || pt.norm, 'UTF8')), 'hex'), 16)
          )
        ORDER BY
            CASE c.status
                WHEN 'live' THEN 0
                WHEN 'draft' THEN 1
                WHEN 'superseded' THEN 2
                ELSE 3
            END ASC,
            CASE
                WHEN c.slug = pt.norm THEN 0
                WHEN public._skos_16497_normalize_tag(c.pref_label) = pt.norm THEN 1
                WHEN EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(c.alt_labels) AS alt
                    WHERE jsonb_typeof(alt) = 'string'
                      AND public._skos_16497_normalize_tag(alt #>> '{}') = pt.norm
                ) THEN 2
                ELSE 3
            END ASC,
            c.node_key ASC
        LIMIT 1
    ) AS best
    WHERE pt.norm <> ''
),
desired_edges AS (
    SELECT DISTINCT
        mc.org_id,
        mc.graph_id,
        mc.point_key,
        mc.norm,
        COALESCE(ls.live_key, mc.matched_key) AS target_concept_key
    FROM matched_concepts mc
    LEFT JOIN live_successor ls
      ON ls.org_id = mc.org_id
     AND ls.graph_id = mc.graph_id
     AND ls.start_key = mc.matched_key
    WHERE mc.matched_key IS NOT NULL
)
INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT
    p.org_id,
    p.graph_id,
    'TAGGED',
    'Point',
    p.node_key,
    'Concept',
    tgt.node_key,
    0,
    '{}'::jsonb
FROM desired_edges e
JOIN public.point p
  ON p.org_id = e.org_id
 AND p.graph_id = e.graph_id
 AND p.node_key = e.point_key
 AND p.tags IS NOT NULL
 AND jsonb_typeof(p.tags) = 'array'
 AND NOT EXISTS (
     SELECT 1
     FROM public.relation r_ex
     WHERE r_ex.org_id = p.org_id
       AND r_ex.graph_id = p.graph_id
       AND r_ex.src_label = 'Point'
       AND r_ex.src_key = p.node_key
       AND r_ex.rel_type = 'TAGGED'
 )
 AND EXISTS (
     SELECT 1
     FROM jsonb_array_elements(p.tags) AS cur_elem
     WHERE jsonb_typeof(cur_elem) = 'string'
       AND public._skos_16497_normalize_tag(cur_elem #>> '{}') = e.norm
 )
JOIN public.concept tgt
  ON tgt.org_id = e.org_id
 AND tgt.graph_id = e.graph_id
 AND tgt.node_key = e.target_concept_key
FOR SHARE OF p FOR KEY SHARE OF tgt
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx)
DO NOTHING;

REVOKE ALL ON FUNCTION public._skos_16497_normalize_tag(text)
    FROM PUBLIC, anon, authenticated, service_role;
DROP FUNCTION public._skos_16497_normalize_tag(text);
