# AIToolSathi PDF Editor Backend Demo v0.1.4

यह अलग PDF Editor demo backend है। OCR और PDF Compress backend इससे अलग हैं; उन्हें बदलने की जरूरत नहीं है।

## v0.1.4 में सुधार
- `pages` को `[1]`, `[1,2]`, `1` या `1,2` रूप में स्वीकार करता है।
- Delete अब चुने गए पेजों को मूल PDF से descending order में हटाता है; बाकी पेजों का क्रम बना रहता है।
- Output page count को expected count से verify करता है; mismatch होने पर 500 error देता है।
- Response headers में `X-Input-Page-Count`, `X-Page-Count` और delete के लिए `X-Deleted-Pages` (हटाए गए 1-based page numbers) और `X-Deleted-Page-Count` (कुल हटे पेज) देता है।
- Extract, Delete, Rotate और PDF Editor Export endpoints उपलब्ध हैं।

## Deploy
GitHub repository के root में `Dockerfile`, `main.py`, `requirements.txt`, `render.yaml` और `README_HI.md` रखें। Render पर deploy करें।

## Test
`/health` पर status `ok` देखें। `/docs` में `/pdf-pages` चुनें। वास्तविक PDF upload करें।
- Delete: operation `delete`, pages `[1]`, rotation खाली। 3-page PDF में output 2 pages होना चाहिए।
- Extract: operation `extract`, pages `[2]`, rotation खाली। Output 1 page होना चाहिए।
- Rotate: operation `rotate`, pages `[1]`, rotation `90`। Output page count input के बराबर होना चाहिए।

Response headers में `X-Input-Page-Count` और `X-Page-Count` की तुलना करें। Delete test में 3 और 2 दिखना चाहिए।


## महत्वपूर्ण
`pages=[5]` का अर्थ केवल पाँचवाँ पेज हटाना है, कुल पाँच पेज नहीं। उदाहरण: 13 पेज में से `[5]` हटाने पर 12 पेज बचेंगे। कुल पाँच पेज हटाने के लिए `[1,2,3,4,5]` दें।
