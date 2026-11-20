#!/usr/bin/env python3
"""Vector patent figures: one geometry source writes PDF and editable SVG sheets."""
from pathlib import Path
from xml.sax.saxutils import escape
import json, math, zipfile
from reportlab.pdfgen import canvas
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfbase import pdfmetrics
FONT_DIR = Path(__file__).resolve().parent / "fonts"
for face, name in [("NimbusSans-Regular","DrawingSans"),("NimbusSans-Bold","DrawingSans-Bold")]:
 pdfmetrics.registerTypeFace(pdfmetrics.EmbeddedType1Face(str(FONT_DIR/(face+".afm")),str(FONT_DIR/(face+".pfb"))))
 pdfmetrics.registerFont(pdfmetrics.Font(name,face,"WinAnsiEncoding"))

OUT=Path(__file__).resolve().parent
PDF=OUT/'Rollback_Patent_Drawings_Revised.pdf'
W,H=612,792
C=canvas.Canvas(str(PDF),pagesize=(W,H),pageCompression=1)
C.setTitle('Evidence Qualified Repair and Resumption of Distributed Workflows - Drawings')
C.setAuthor('')
SVG=[]; TEXT=[]; REFS={}; N=0

def start(n):
 global SVG,N
 N=n; SVG=['<svg xmlns="http://www.w3.org/2000/svg" width="612pt" height="792pt" viewBox="0 0 612 792">','<rect width="612" height="792" fill="white"/>']
 text(315,45,f'{n}/8',11,align='center')

def line(points, arrow=False, width=1.05):
 C.setLineWidth(width); C.setStrokeColorRGB(0,0,0)
 p=C.beginPath();p.moveTo(points[0][0],H-points[0][1])
 for x,y in points[1:]:p.lineTo(x,H-y)
 C.drawPath(p)
 SVG.append('<polyline points="'+' '.join(f'{x},{y}' for x,y in points)+'" fill="none" stroke="black" stroke-width="'+str(width)+'"/>')
 if arrow:
  x,y=points[-1]; x0,y0=points[-2]; ang=math.atan2(y-y0,x-x0); a=5.3; b=2.6
  pts=[(x,y),(x-a*math.cos(ang)+b*math.sin(ang),y-a*math.sin(ang)-b*math.cos(ang)),(x-a*math.cos(ang)-b*math.sin(ang),y-a*math.sin(ang)+b*math.cos(ang))]
  poly(pts,fill=True)

def poly(points,fill=False):
 p=C.beginPath();p.moveTo(points[0][0],H-points[0][1])
 for x,y in points[1:]:p.lineTo(x,H-y)
 p.close();C.drawPath(p,fill=int(fill),stroke=1)
 SVG.append('<polygon points="'+' '.join(f'{x},{y}' for x,y in points)+'" fill="'+('black' if fill else 'white')+'" stroke="black" stroke-width="1.05"/>')

def rect(x,y,w,h,width=1.05):
 C.setLineWidth(width);C.rect(x,H-y-h,w,h,stroke=1,fill=0)
 SVG.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="none" stroke="black" stroke-width="{width}"/>')

def text(x,y,s,size=11,align='left',bold=False,bg=False):
 font='DrawingSans-Bold' if bold else 'DrawingSans'
 tw=stringWidth(s,font,size)
 left=x-(tw/2 if align=='center' else tw if align=='right' else 0)
 if bg:
  C.setFillColorRGB(1,1,1);C.rect(left-3,H-y-3,tw+6,size+5,stroke=0,fill=1);C.setFillColorRGB(0,0,0)
  SVG.append(f'<rect x="{left-3}" y="{y-size-2}" width="{tw+6}" height="{size+5}" fill="white"/>')
 C.setFont(font,size);C.drawString(left,H-y,s)
 SVG.append(f'<text x="{x}" y="{y}" font-family="Arial,Helvetica,sans-serif" font-size="{size}" font-weight="'+('bold' if bold else 'normal')+'" text-anchor="'+{'left':'start','center':'middle','right':'end'}[align]+'">'+escape(s)+'</text>')
 TEXT.append(dict(sheet=N,x=round(left,2),y=y,width=round(tw,2),size=size,text=s))

def lines(x,y,items,size=11,leading=14,align='left',bold=False):
 for i,s in enumerate(items):text(x,y+i*leading,s,size,align,bold)

def box(x,y,w,h,title,body=(),ref=None,size=11):
 rect(x,y,w,h)
 text(x+w/2,y+18,title,11.5,align='center',bold=True)
 if body:
  line([(x,y+26),(x+w,y+26)],width=.75)
  lines(x+10,y+43,body,size=size,leading=14)
 if ref:REFS[str(ref)]=title

def centerbox(x,y,w,h,items,ref=None):
 rect(x,y,w,h); leading=14; yy=y+(h-len(items)*leading)/2+11
 for i,s in enumerate(items):text(x+w/2,yy+i*leading,s,11,align='center',bold=(i==0))
 if ref:REFS[str(ref)]=items[0]

def label(x,y,s):text(x,y,s,11,align='center',bg=True)

def end():
 text(315,750,f'FIG. {N}',14,align='center',bold=True)
 SVG.append('</svg>');(OUT/f'FIG_{N:02}.svg').write_text('\n'.join(SVG))
 C.showPage()

# FIG. 1 - system boundaries and persistent record responsibilities.
start(1)
centerbox(72,78,194,63,['105 PROPOSING AGENT','Proposed operations','No participant credentials'],105)
centerbox(348,78,210,63,['106 VERSIONED INPUTS','Graph / policy / manifests'],106)
rect(72,175,486,398,1.3);text(315,553,'100 COORDINATION SYSTEM',12,align='center',bold=True);REFS['100']='Coordination system boundary'
box(88,219,208,80,'110 PLANNER / COMPILER',['Normalize operations','Compile scoped obligations','Select eligible verifiers'],110)
box(334,219,208,80,'130 EVIDENCE VERIFIER',['Authenticate source / tenant','Bind operation and resources','Test predicate / closure'],130)
line([(169,141),(169,219)],True)
line([(453,141),(453,159),(285,159),(285,219)],True)
line([(453,159),(453,219)],True)
box(88,342,224,188,'120 DURABLE LEDGER',['121 Execution / graph / policy','      owner epoch / revisions','122 Immutable plans; effect evidence','123 Obligations; satisfaction links','      unresolved business obligations','124 Consumed tokens; action keys','125 Authorized dispatch outbox'],120)
box(344,367,198,137,'140 CREDENTIAL GATEWAY',['Validate bound authorization','Check action / parameters','Atomic consume + outbox','Participant credentials','Sole authenticated call path'],140)
line([(192,299),(192,342)],True)
line([(438,299),(438,367)],True)
line([(334,273),(320,273),(320,357),(312,357)],True)
line([(312,456),(344,456)],True)
label(324,444,'state')
line([(443,504),(443,591),(145,591),(145,628)],True)
line([(315,591),(315,628)],True)
line([(485,591),(485,628)],True)
line([(443,591),(485,591)])
label(315,580,'Authorized participant requests')
centerbox(72,628,146,78,['150 NATIVE','Reserve / cancel','Participant fence','Terminal certificate'],150)
centerbox(242,628,146,78,['160 VERSIONED','Conditional write','Versioned inverse','Authoritative query'],160)
centerbox(412,628,146,78,['170 REPAIR','Create / assign','Work-item evidence','Scoped completion'],170)
line([(145,706),(145,720),(566,720),(566,259),(542,259)],True)
line([(315,706),(315,720)])
line([(485,706),(485,720)])
text(552,554,'Evidence',11,align='right',bg=True)
REFS.update({'105':'Proposing agent outside credential boundary','106':'Versioned graph, policy and operation manifests','121':'Execution and bound revisions','122':'Plans and append-only effect evidence','123':'Obligations, links and residual records','124':'Consumed tokens and logical action keys','125':'Authorized dispatch outbox'})
end()

# FIG. 2 - separate records; a scoped edge does not erase the business obligation.
start(2)
box(72,78,224,87,'210 ORIGINAL PREDECESSOR',['operation_id: reassignment-1','subject: resources R','outcome: FAILED / UNKNOWN'],210)
box(334,78,224,156,'220 DEPENDENCY OBLIGATIONS',['221 O-status -> successor 250','222 O-complete -> successor 251','predicate: resources R reassigned','tenant / subject_scope: R','accepted_witness / verifier_id','freshness / closure / policy_rev'],220)
line([(296,118),(334,118)],True)
box(72,205,224,128,'230 AUTHORIZED ALTERNATIVE',['alternative_id: A-handoff','obligation_id: O-status only','repair: create + assign case','predicate: case covers R','action_scope: handoff notice','residual_rule: retain reassignment'],230)
line([(296,220),(315,220),(315,201),(334,201)],True)
box(72,374,224,128,'240 VERIFIED REPAIR WITNESS',['repair_operation_id: case-31','evidence_id; expected source','tenant / subject_scope: R','case created + owner q7 assigned','stable operation / request digest','verification revision: e'],240)
line([(184,333),(184,374)],True)
rect(320,267,246,283,1.3);text(443,286,'242 ATOMIC RECORD UPDATE',11.5,align='center',bold=True)
box(334,301,218,100,'241 SATISFACTION LINK',['O-status / A-handoff / case-31','evidence_ids / subject_scope: R','Link applies to O-status only','Original outcome is preserved'],241)
line([(296,390),(334,390)],True)
box(334,424,218,107,'260 RETAINED BUSINESS DUTY',['required: resources R reassigned','status: OPEN; accountable owner q7','resolution predicate / handle','261 evidence revision: e -> e+1'],260)
line([(443,401),(443,424)],True)
centerbox(72,593,224,83,['250 HANDOFF STATUS','PERMITTED under A-handoff','"Reassignment pending; case-31"'],250)
centerbox(334,593,224,83,['251 COMPLETION STATUS','BLOCKED by obligation 260','"Reassignment complete"'],251)
line([(334,353),(307,353),(307,568),(184,568),(184,593)],True)
line([(443,550),(443,593)],True)
label(184,559,'Scoped edge satisfied')
label(443,575,'Stronger predicate unmet')
text(315,712,'Link 241 and open obligation 260 coexist in the bound result.',11,align='center')
REFS.update({'221':'Status-notification dependency obligation','222':'Completion-notification dependency obligation','242':'Atomic satisfaction-link and residual update','261':'Evidence revision advancement'})
end()

# FIG. 3 - compiler rejection paths, with explicit prerequisites.
start(3)
rect(72,78,486,113);text(315,97,'310 FROZEN COMPILATION INPUTS',12,align='center',bold=True)
line([(72,105),(558,105)],width=.75);line([(234,105),(234,191)],width=.75);line([(396,105),(396,191)],width=.75)
lines(153,123,['311 Graph revision','Nodes / dependencies','Subject resources','Canonical parameters'],align='center')
lines(315,123,['312 Policy revision','Allowed alternatives','Successor action scopes','Residual rules'],align='center')
lines(477,123,['313 API manifests','Evidence authority','Version / idempotency','Closure mechanisms'],align='center')
box(72,226,486,87,'320 DERIVED REQUIREMENTS',['Bind predicate + tenant / subject scope to each successor obligation','Resolve witness form, verifier, freshness and temporal-closure rule','Resolve authorized repair, permitted action scope and residual rule'],320)
line([(315,191),(315,226)],True)
text(315,342,'330 ELIGIBILITY CHECKS',12,align='center',bold=True)
centerbox(72,357,240,58,['331 Graph and identities valid?','Cycles supported or bounded?'],331)
centerbox(368,357,190,58,['341 REJECT STRUCTURE','Invalid / unbounded graph'],341)
line([(192,313),(192,357)],True);line([(312,386),(368,386)],True);label(340,378,'NO')
centerbox(72,452,240,58,['332 Alternative fully specified?','Scope, verifier, residual rule'],332)
centerbox(368,452,190,58,['342 REJECT ALTERNATIVE','Missing required scope'],342)
line([(192,415),(192,452)],True);label(212,438,'YES');line([(312,481),(368,481)],True);label(340,473,'NO')
centerbox(72,547,240,58,['333 Manifest supports verifier?','Authority, version and closure'],333)
centerbox(368,547,190,58,['343 BLOCK / RETAIN OPEN','No eligible evidence route'],343)
line([(192,510),(192,547)],True);label(212,533,'YES');line([(312,576),(368,576)],True);label(340,568,'NO')
box(72,647,486,68,'350 PERSISTED COMPILED PLAN',['Obligation / alternative records + canonical input digest','Persistence precedes dispatch of every governed action'],350)
line([(192,605),(192,647)],True);label(212,632,'YES')
text(463,628,'340 NONRELEASE RESULTS',11,align='center',bold=True)
REFS.update({'310':'Frozen graph, policy and manifest inputs','311':'Graph revision input','312':'Policy revision input','313':'Operation-specific manifest input','330':'Eligibility decisions','340':'Nonrelease results'})
end()

# FIG. 4 - scoped excerpts, with forward/inverse uncertainty kept distinct.
start(4)
text(315,87,'400 SCOPED STATE EXCERPTS: SEPARATE RECORD FIELDS',11.5,align='center',bold=True)
rect(72,109,486,96);text(84,128,'DISPATCH STATUS',11.5,bold=True)
centerbox(88,147,166,43,['410 READY','No request sent'],410)
centerbox(344,147,197,43,['420 DISPATCHED_PENDING','Persist before transmission'],420)
line([(254,169),(344,169)],True);label(299,158,'Persist intent')
rect(72,235,486,163);text(84,254,'FORWARD EFFECT STATUS',11.5,bold=True)
centerbox(88,271,209,49,['430 EFFECT_CONFIRMED','Authoritative forward evidence'],430)
centerbox(344,271,197,49,['441 FORWARD UNKNOWN (440)','Query original forward ID'],441)
line([(444,205),(444,271)],True);label(444,226,'Timeout / lost response')
line([(344,296),(297,296)],True);label(320,286,'effect')
centerbox(88,349,209,37,['431 COMMITTED EFFECT RETAINED','No automatic compensation'],431)
centerbox(344,349,197,37,['443 VERIFIED_NO_EFFECT','Authoritative nonexecution + closure'],443)
line([(192,320),(192,349)],True);label(192,339,'COMMIT / retain effect')
line([(442,320),(442,349)],True);label(442,339,'No-effect proof + closure')
rect(72,426,486,194);text(84,445,'RECOVERY STATUS',11.5,bold=True)
centerbox(88,474,209,57,['450 COMPENSATION_PENDING','Durable inverse intent','Original effect history preserved'],450)
centerbox(344,474,197,57,['442 INVERSE UNKNOWN (440)','Inverse timeout / lost response','Query original inverse ID'],442)
line([(88,296),(78,296),(78,459),(192,459),(192,474)],True)
label(192,465,'Only authorized abort / compensation')
line([(297,503),(344,503)],True)
centerbox(88,562,209,44,['460 VERIFIED_TERMINAL','Inverse predicate AND closure verified'],460)
line([(192,531),(192,562)],True);label(192,552,'Verified inverse evidence')
line([(442,531),(442,584),(297,584)],True);label(442,552,'If inverse + closure proved')
box(72,650,486,70,'470 OPEN ORIGINAL / CONFLICT OBLIGATIONS',['471 Reevaluate using forward, inverse and closure evidence','Retain unmet goals; verified nonexecution alone does not fulfill them'],470)
line([(541,367),(550,367),(550,636),(480,636),(480,650)],True)
line([(541,504),(550,504)])
line([(88,503),(78,503),(78,636),(192,636),(192,650)],True)
label(192,641,'If unresolved / conflict')
REFS.update({'400':'Scoped excerpts of separate dispatch, effect, recovery and obligation fields','431':'Committed forward effect retained without automatic compensation','440':'Uncertain outcome scoped to the forward or inverse operation','441':'Forward operation unknown; query original forward identifier','442':'Inverse operation unknown; query original inverse identifier','443':'Authoritative verified nonexecution with applicable temporal closure','471':'Original-obligation reevaluation using forward, inverse and closure evidence'})
end()

# FIG. 5 - conditional inverse against post-version; independent late-effect closure.
start(5)
box(72,78,224,115,'510 IMMUTABLE PRE-DISPATCH PLAN',['resource R / original version v0','prior values / inverse template','forward request digest','canonical sealed plan digest','Never rewritten with later evidence'],510)
centerbox(350,78,208,115,['520 FORWARD UPDATE','If-Match: v0','R: v0 -> v1','Stable operation identifier'],520)
line([(296,135),(350,135)],True)
box(350,230,208,101,'530 APPEND-ONLY EVIDENCE',['R / forward post-version v1','operation + request digest','creation / update provenance','References sealed plan digest'],530)
line([(454,193),(454,230)],True)
centerbox(72,230,224,101,['521 CONCURRENT WRITER','May change R: v1 -> v2','Newer state must be preserved'],521)
centerbox(194,376,242,73,['540 CONDITIONAL INVERSE','Restore prior values / If-Match: v1','Delete: creation provenance +','dependent-resource conditions'],540)
line([(454,331),(454,352),(315,352),(315,376)],True)
line([(184,331),(184,413),(194,413)],True)
centerbox(72,497,224,73,['550 AUTHORITATIVE VERIFICATION','Inverse accepted is intermediate','Verify target resource predicate'],550)
centerbox(350,497,208,73,['560 CONFLICT OBLIGATION','Current version v2 != v1','Reject inverse; retain obligation'],560)
line([(247,449),(247,475),(184,475),(184,497)],True);label(184,466,'Version matches v1')
line([(385,449),(385,475),(454,475),(454,497)],True);label(454,466,'Version differs: v2')
box(72,612,486,99,'551 TEMPORAL-CLOSURE TEST',['Target predicate + exclusion of outstanding contradictory effects','Participant fence / cancellation or supported acceptance deadline','Resource absence alone does not exclude a queued delayed create','Missing closure -> open obligation; verified closure -> terminal'],551)
line([(184,570),(184,612)],True)
text(454,604,'Reconcile; do not overwrite v2',11,align='center')
REFS['521']='Intervening version update';REFS['551']='Temporal closure after inverse execution'
end()

# FIG. 6 - two successor lanes, the central semantic distinction.
start(6)
box(72,78,486,73,'610 ORIGINAL PREDICATE UNMET',['Required: resources R reassigned; original outcome remains recorded','Replacement effect requires nonexecution / deduplication safety evidence'],610)
box(72,183,486,87,'620 EXPLICIT POLICY ALTERNATIVE',['For O-status only: create and assign a work item covering resources R','Permitted successor: accountable-handoff status notice (250)','O-complete still requires actual reassignment; original duty remains open'],620)
line([(315,151),(315,183)],True)
box(72,302,486,73,'630 REPAIR DISPATCH AND EVIDENCE',['New repair operation case-31 linked to original operation + alternative','Verify source, scope, creation, assignment to q7, freshness and closure'],630)
line([(315,270),(315,302)],True)
text(315,409,'640 EVALUATE EACH SUCCESSOR PREDICATE SEPARATELY',11.5,align='center',bold=True)
centerbox(72,433,224,77,['641 HANDOFF PREDICATE','Work item covering R created','and assigned to authorized q7?'],641)
centerbox(334,433,224,77,['642 COMPLETION PREDICATE','Authoritative evidence proves','resources R actually reassigned?'],642)
line([(315,375),(315,388),(82,388),(82,433)],True)
line([(315,388),(548,388),(548,433)],True)
box(72,558,224,105,'650 QUALIFIED STATUS EDGE',['Verified case evidence: YES','Store O-status satisfaction link','250 handoff status permitted','status_code=PENDING; template v3'],650)
box(334,558,224,105,'660 COMPLETION STILL BLOCKED',['Case creation alone: NO','Retain reassignment duty 260','251 completion notice blocked','Owner q7; resolution still required'],660)
line([(184,510),(184,558)],True);label(184,541,'Case witness satisfies alternative')
line([(446,510),(446,558)],True);label(446,541,'Case witness does not prove work')
text(315,693,'Approved template version + typed status + exact rendered request digest.',11,align='center')
text(315,709,'Link + retained obligation + evidence revision update are atomic.',11,align='center')
text(315,725,'Later verified reassignment can release 251 under a new revision.',11,align='center')
REFS['640']='Independent successor-predicate evaluation';REFS['641']='Handoff predicate test';REFS['642']='Original completion predicate test'
end()

# FIG. 7 - atomic authorization, deadline-aware claim and honest crash recovery.
start(7)
box(72,78,236,83,'710 BOUND CURRENT STATE',['Graph / policy / evidence revisions','Links + unresolved obligations','Action scope / normalized parameters'],710)
box(332,78,226,83,'720 TOKEN VALIDATION',['Signature / issuer / audience / tenant','Expiry / token_id / bound digest','Exact requested action and payload'],720)
line([(308,114),(332,114)],True)
rect(72,190,486,251,1.4);text(315,210,'730 ATOMIC LEDGER AUTHORIZATION TRANSACTION',11.5,align='center',bold=True)
line([(72,220),(558,220)],width=.75)
lines(86,240,['731 Recheck signature / issuer / audience / tenant / expiry IN transaction',
      '      Read / compare CURRENT revisions + trust-registry epoch','732 Check action scope / normalized parameters / residuals / exact request hash','733 Require unused token_id; unique logical action occurrence:','      (tenant, execution, logical_action_id)','      Same action + same payload -> existing outbox item','      Same action + different payload -> CONFLICT','734 Consume token_id and insert exact authorized request:','      request digest / stable action key / dispatch deadline','735 COMMIT ALL, or rollback all'],leading=17)
line([(445,161),(445,190)],True)
line([(110,441),(110,467),(162,467)],True)
text(166,471,'Rollback / precommit crash: no dispatchable item',11)
centerbox(72,494,486,61,['740 CLAIM COMMITTED OUTBOX ITEM','Before claim: deadline + current guard / registry epoch; suppress stale item','Postcommit crash: recover same item, never mint a replacement effect'],740)
line([(534,441),(534,494)],True)
centerbox(72,592,224,76,['750 DEDUPLICATION / QUERY','Same operation ID and action key','Only within supported contract','Reconcile authoritative outcome'],750)
centerbox(334,592,224,76,['751 NON-IDEMPOTENT / NO QUERY','Conditional single-attempt claim','Crash with no outcome -> UNKNOWN','No automatic resend'],751)
line([(315,555),(315,574),(184,574),(184,592)],True)
line([(315,574),(446,574),(446,592)],True)
text(315,693,'760 ACKNOWLEDGED OUTCOME OR RETAINED UNCERTAINTY',11.5,align='center',bold=True)
text(315,716,'Strict cutoff after claim requires a participant-enforced condition.',11,align='center')
REFS.update({'731':'Recheck token authentication and expiry; compare current revisions and registry epoch','732':'Validate action scope, normalized parameters, residual constraints and exact request hash','733':'Single-use token and logical action uniqueness','734':'Consume token and insert exact dispatch record','735':'Atomic authorization commit','751':'Single-attempt non-idempotent recovery','760':'Acknowledged outcome or uncertain outcome'})
end()

# FIG. 8 - separate issuer observation, merchant refund and host recovery lanes.
start(8)
box(72,78,486,73,'810 APPROVED REFUND OBLIGATION',['Original payment / amount / currency / approved destination','Decision rights and policy prerequisites supplied by authorized systems'],810)
centerbox(72,189,224,76,['820 PROCESSOR REFUND REQUEST','Record dispatch before transmission','Stable refund ID / exact amount','Accepted != issuer credit observed'],820)
centerbox(334,189,224,76,['850 HOST RECOVERY OBLIGATION','Separate amount / owner / status','Independent if policy permits','Required prerequisites still enforced'],850)
line([(184,151),(184,189)],True)
line([(446,151),(446,189)],True)
centerbox(72,310,224,74,['830 REFUND UNKNOWN','Timeout / lost response','Query ORIGINAL refund identifier','No replacement refund by timeout'],830)
centerbox(334,310,224,74,['821 REFUND ACCEPTANCE EVIDENCE','Authoritative processor acceptance','Permits scoped acceptance notice','Does not prove received credit'],821)
line([(184,265),(184,310)],True);label(184,294,'Ambiguous outcome')
line([(296,226),(315,226),(315,347),(334,347)],True)
centerbox(72,428,224,79,['831 ACTIVE BANK DISPUTE','Plus unresolved refund outcome','Mutual-exclusion / reconciliation','obligation blocks additional credit'],831)
centerbox(334,428,224,79,['840 ISSUER CREDIT OBSERVED','Separate authoritative credit evidence','Bound payment / amount / currency','Satisfies customer-credit predicate'],840)
line([(184,384),(184,428)],True);label(184,408,'If dispute is active')
line([(446,415),(446,428)],True)
label(446,408,'Independent issuer evidence')
centerbox(72,558,224,77,['832 PERMITTED CONTINUATION','Investigation / reconciliation','Accurate status notification','No unauthorized duplicate credit'],832)
centerbox(334,558,224,77,['860 RETAINED RESIDUAL STATUS','Host recovery can remain OPEN','Credit and recovery evaluated','as distinct obligations'],860)
line([(184,507),(184,558)],True)
line([(446,507),(446,558)],True)
line([(558,227),(566,227),(566,597),(558,597)],True)
text(315,680,'Processor acceptance, issuer credit and host collection are distinct facts.',11,align='center')
text(315,700,'A collection work item proves handoff, not collected funds.',11,align='center')
REFS.update({'821':'Processor refund-acceptance evidence','831':'Dispute and uncertain-refund mutual-exclusion obligation','832':'Permitted reconciliation and status actions'})
end()

C.save()
(OUT/'reference_numeral_index.json').write_text(json.dumps(REFS,indent=2))
(OUT/'reference_numerals.json').write_text(json.dumps(REFS,indent=2))
(OUT/'drawing_text_positions.json').write_text(json.dumps(TEXT,indent=2))
with zipfile.ZipFile(OUT/'Rollback_Patent_Drawings_Editable.zip','w',zipfile.ZIP_DEFLATED) as z:
 for f in sorted(OUT.glob('FIG_*.svg')):z.write(f,f.name)
 for name in ['build_patent_drawings.py','reference_numeral_index.json','reference_numerals.json','README.txt']:z.write(OUT/name,name)
 for f in sorted((OUT/'fonts').glob('*')):z.write(f,'fonts/'+f.name)
print(PDF)
